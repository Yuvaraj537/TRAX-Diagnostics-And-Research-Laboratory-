

from contextlib import asynccontextmanager
from datetime import datetime, timezone
from math import isfinite, exp
from pathlib import Path
import os

import mysql.connector
from mysql.connector import Error

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from pydantic import BaseModel, Field, field_validator


# ==========================================
# 1. PROJECT PATH
# ==========================================

BASE_DIR = Path(__file__).resolve().parent


# ==========================================
# 2. MYSQL CONFIGURATION
# ==========================================

DB_CONFIG = {
    "host": "127.0.0.1",
    "port": 3306,
    "user": "root",
    "password": os.getenv("MYSQL_PASSWORD", ""),
    "database": "graft360",
    "connection_timeout": 10
}


# ==========================================
# 3. MODEL PARAMETERS
# ==========================================

# Research demonstration coefficients only.
# These are not clinically validated model parameters.

MODEL = {
    "intercept": -2.85,
    "dd_cfDNA_coefficient": 2.10,
    "cp_mL_coefficient": 0.025,
    "Topt": 0.3318
}


# ==========================================
# 4. DATABASE CONNECTION
# ==========================================

def get_db():

    return mysql.connector.connect(**DB_CONFIG)


# ==========================================
# 5. DATABASE VERIFICATION
# ==========================================

def verify_database():

    conn = None
    cursor = None

    try:

        if not DB_CONFIG["password"]:
            raise RuntimeError(
                "MYSQL_PASSWORD is not configured."
            )

        conn = get_db()
        cursor = conn.cursor()

        cursor.execute("SELECT DATABASE()")

        database = cursor.fetchone()[0]

        if database != "graft360":
            raise RuntimeError("Incorrect database selected.")

        cursor.execute("""
            SELECT COUNT(*)
            FROM information_schema.tables
            WHERE table_schema = 'graft360'
            AND table_name = 'patient_results'
        """)

        exists = cursor.fetchone()[0]

        if exists != 1:
            raise RuntimeError(
                "Table patient_results does not exist."
            )

        print("MySQL connected successfully!")
        print("Database:", database)
        print("Table: patient_results")

    except Error as error:

        raise RuntimeError(
            f"MySQL connection failed: {error}"
        ) from error

    finally:

        if cursor:
            cursor.close()

        if conn and conn.is_connected():
            conn.close()


# ==========================================
# 6. FASTAPI LIFESPAN
# ==========================================

@asynccontextmanager
async def lifespan(app: FastAPI):

    verify_database()

    yield


# ==========================================
# 7. FASTAPI APPLICATION
# ==========================================

app = FastAPI(
    title="Graft 360 API",
    description="Graft 360 Research Demonstration System",
    version="2.1.0",
    lifespan=lifespan
)


# ==========================================
# 8. STATIC FILES AND TEMPLATES
# ==========================================

static_dir = BASE_DIR / "static"
template_dir = BASE_DIR / "templates"

if static_dir.exists():

    app.mount(
        "/static",
        StaticFiles(directory=static_dir),
        name="static"
    )

templates = Jinja2Templates(
    directory=template_dir
)


# ==========================================
# 9. PATIENT INPUT SCHEMA
# ==========================================

class PatientInput(BaseModel):

    patient_id: str = Field(
        min_length=1,
        max_length=100
    )

    test_date: str

    C_rxn_copies_uL: float

    V_rxn_uL: float

    V_template_uL: float

    V_elution_uL: float

    V_plasma_mL: float

    Zygosity_Z: float

    dd_cfDNA_pct: float

    @field_validator("patient_id")
    @classmethod
    def validate_patient_id(cls, value):

        value = value.strip()

        if not value:
            raise ValueError("Patient ID cannot be empty.")

        return value

    @field_validator(
        "C_rxn_copies_uL",
        "V_rxn_uL",
        "V_template_uL",
        "V_elution_uL",
        "V_plasma_mL",
        "Zygosity_Z",
        "dd_cfDNA_pct"
    )
    @classmethod
    def validate_finite(cls, value):

        if not isfinite(value):
            raise ValueError("Values must be finite numbers.")

        return value


# ==========================================
# 10. CALCULATION AND VALIDATION
# ==========================================

def calculate_result(data: PatientInput):

    values = data.model_dump()

    if values["C_rxn_copies_uL"] < 0:
        raise ValueError(
            "Reaction copies cannot be negative."
        )

    if values["dd_cfDNA_pct"] < 0:
        raise ValueError(
            "dd-cfDNA percentage cannot be negative."
        )

    positive_fields = [
        "V_rxn_uL",
        "V_template_uL",
        "V_elution_uL",
        "V_plasma_mL",
        "Zygosity_Z"
    ]

    for field in positive_fields:

        if values[field] <= 0:
            raise ValueError(
                f"{field} must be greater than zero."
            )

    try:

        test_date = datetime.strptime(
            data.test_date,
            "%Y-%m-%d"
        ).date()

        if test_date.isoformat() != data.test_date:
            raise ValueError()

    except ValueError:

        raise ValueError(
            "Date must be in YYYY-MM-DD format."
        )

    # ======================================
    # CP/ML CALCULATION
    # ======================================

    cp_ml = (
        values["C_rxn_copies_uL"]
        * (values["V_rxn_uL"] / values["V_template_uL"])
        * (values["V_elution_uL"] / values["V_plasma_mL"])
        * values["Zygosity_Z"]
    )

    if not isfinite(cp_ml):
        raise ValueError("Calculated cp_mL is invalid.")

    # ======================================
    # ETA CALCULATION
    # ======================================

    eta = (
        MODEL["intercept"]
        + MODEL["dd_cfDNA_coefficient"]
        * values["dd_cfDNA_pct"]
        + MODEL["cp_mL_coefficient"]
        * cp_ml
    )

    if not isfinite(eta):
        raise ValueError("Calculated eta is invalid.")

    # ======================================
    # PROBABILITY CALCULATION
    # ======================================

    bounded_eta = max(-700.0, min(700.0, eta))

    probability = 1 / (1 + exp(-bounded_eta))

    # ======================================
    # CM SCORE
    # ======================================

    cm_score = (
        probability / MODEL["Topt"]
    ) - 1

    # ======================================
    # PROTOTYPE STATUS
    # ======================================

    status = (
        "High Risk"
        if cm_score >= 0
        else "Low Risk"
    )

    return {
        "values": values,
        "cp_mL": cp_ml,
        "eta": eta,
        "probability": probability,
        "cm_score": cm_score,
        "prototype_status": status
    }


# ==========================================
# 11. HOME PAGE
# ==========================================

@app.get("/", response_class=HTMLResponse)
async def home(request: Request):

    index_file = template_dir / "index.html"

    if not index_file.exists():
        raise HTTPException(
            status_code=404,
            detail="templates/index.html was not found."
        )

    return templates.TemplateResponse(
        request=request,
        name="index.html",
        context={}
    )


# ==========================================
# 12. API HEALTH CHECK
# ==========================================

@app.get("/api/health")
async def health():

    conn = None

    try:

        conn = get_db()

        cursor = conn.cursor()

        cursor.execute("SELECT DATABASE()")

        database = cursor.fetchone()[0]

        cursor.close()

        return {
            "status": "connected",
            "database": database,
            "message": "MySQL connection successful"
        }

    except Error as error:

        raise HTTPException(
            status_code=500,
            detail=f"Database connection failed: {error}"
        )

    finally:

        if conn and conn.is_connected():
            conn.close()


# ==========================================
# 13. PREDICTION AND DATABASE INSERT
# ==========================================

@app.post("/api/predict", status_code=201)
async def predict(data: PatientInput):

    try:

        result = calculate_result(data)

    except ValueError as error:

        raise HTTPException(
            status_code=400,
            detail=str(error)
        )

    values = result["values"]

    conn = None
    cursor = None

    try:

        conn = get_db()

        cursor = conn.cursor()

        query = """
        INSERT INTO patient_results (
            patient_id,
            test_date,
            C_rxn_copies_uL,
            V_rxn_uL,
            V_template_uL,
            V_elution_uL,
            V_plasma_mL,
            Zygosity_Z,
            dd_cfDNA_pct,
            cp_mL,
            eta,
            probability,
            cm_score,
            prototype_status,
            created_at
        )
        VALUES (
            %s, %s, %s, %s, %s,
            %s, %s, %s, %s, %s,
            %s, %s, %s, %s, %s
        )
        """

        insert_values = (
            values["patient_id"],
            values["test_date"],
            values["C_rxn_copies_uL"],
            values["V_rxn_uL"],
            values["V_template_uL"],
            values["V_elution_uL"],
            values["V_plasma_mL"],
            values["Zygosity_Z"],
            values["dd_cfDNA_pct"],
            result["cp_mL"],
            result["eta"],
            result["probability"],
            result["cm_score"],
            result["prototype_status"],
            datetime.now(timezone.utc).replace(tzinfo=None)
        )

        cursor.execute(query, insert_values)

        conn.commit()

        record_id = cursor.lastrowid

        return {
            "id": record_id,
            "patient_id": values["patient_id"],
            "test_date": values["test_date"],
            "cp_mL": round(result["cp_mL"], 4),
            "eta": round(result["eta"], 4),
            "probability_percent": round(
                result["probability"] * 100, 2
            ),
            "cm_score": round(result["cm_score"], 4),
            "prototype_status": result["prototype_status"],
            "notice": (
                "Research demonstration only. "
                "Not clinically validated. "
                "Not for diagnosis or treatment."
            )
        }

    except Error as error:

        if conn and conn.is_connected():
            conn.rollback()

        raise HTTPException(
            status_code=500,
            detail=f"Database insertion failed: {error}"
        )

    finally:

        if cursor:
            cursor.close()

        if conn and conn.is_connected():
            conn.close()


# ==========================================
# 14. GET ALL PATIENT RECORDS
# ==========================================

@app.get("/api/patients")
async def list_patients():

    conn = None
    cursor = None

    try:

        conn = get_db()

        cursor = conn.cursor(dictionary=True)

        cursor.execute("""
            SELECT *
            FROM patient_results
            ORDER BY id DESC
            LIMIT 100
        """)

        return cursor.fetchall()

    except Error as error:

        raise HTTPException(
            status_code=500,
            detail=f"Database query failed: {error}"
        )

    finally:

        if cursor:
            cursor.close()

        if conn and conn.is_connected():
            conn.close()


# ==========================================
# 15. GET PATIENT HISTORY
# ==========================================

@app.get("/api/patients/{patient_id}")
async def get_patient(patient_id: str):

    conn = None
    cursor = None

    try:

        conn = get_db()

        cursor = conn.cursor(dictionary=True)

        cursor.execute("""
            SELECT *
            FROM patient_results
            WHERE patient_id = %s
            ORDER BY id DESC
        """, (patient_id,))

        rows = cursor.fetchall()

        if not rows:

            raise HTTPException(
                status_code=404,
                detail="Patient not found."
            )

        return rows

    except Error as error:

        raise HTTPException(
            status_code=500,
            detail=f"Database query failed: {error}"
        )

    finally:

        if cursor:
            cursor.close()

        if conn and conn.is_connected():
            conn.close()


# ==========================================
# 16. RUN APPLICATION
# ==========================================

if __name__ == "__main__":

    import uvicorn

    uvicorn.run(
        "app:app",
        host="127.0.0.1",
        port=8000,
        reload=True
    )
