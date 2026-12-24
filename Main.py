import asyncio
import hashlib
import os
import uuid
from datetime import datetime, timezone
from typing import List, Optional

import psycopg
import resend
from fastapi import BackgroundTasks, FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from jinja2 import Template
from psycopg.types.json import Jsonb
from pydantic import BaseModel, EmailStr
from weasyprint import HTML

# --- Config (set these in Render / Railway Environment Variables) ---
DATABASE_URL = os.getenv("DATABASE_URL")  # Optional: omit if you only want email delivery
resend.api_key = os.getenv("RESEND_API_KEY", "")

# For testing on Resend before verifying a custom domain, use "onboarding@resend.dev"
FROM_EMAIL = os.getenv("FROM_EMAIL", "onboarding@resend.dev")
COMPLIANCE_EMAIL = os.getenv("COMPLIANCE_EMAIL", "your-email@example.com")
MLRO_EMAIL = os.getenv("MLRO_EMAIL", COMPLIANCE_EMAIL)
ALLOWED_ORIGIN = os.getenv("ALLOWED_ORIGIN", "*")  # Set to your Vercel/Netlify URL in production

app = FastAPI(title="eCOS Onboarding API")

app.add_middleware(
    CORSMiddleware,
    allow_origins=[ALLOWED_ORIGIN] if ALLOWED_ORIGIN != "*" else ["*"],
    allow_methods=["POST", "GET"],
    allow_headers=["*"],
)


# --- Request Models ---
class PreviousName(BaseModel):
    fullName: str
    reason: Optional[str] = None


class AddressItem(BaseModel):
    line1: str
    postcode: str
    moveInDate: str


class OnboardingSubmission(BaseModel):
    fullName: str
    dob: str
    email: EmailStr
    phone: str
    nationality: str
    referralSource: str
    referrerName: Optional[str] = None
    pepDeclared: bool = False
    previousNames: List[PreviousName] = []
    addresses: List[AddressItem] = []
    signatureDataUrl: str


# --- A4 PDF HTML Template ---
PDF_TEMPLATE = Template("""
<!DOCTYPE html>
<html>
<head>
  <meta charset="utf-8" />
  <style>
    @page {
      size: A4;
      margin: 18mm;
      @bottom-right {
        content: "Page " counter(page) " of " counter(pages);
        font-size: 9pt;
        color: #64748b;
      }
    }
    body { font-family: Arial, sans-serif; color: #0f172a; font-size: 10pt; line-height: 1.4; }
    h1 { font-size: 16pt; margin-bottom: 2px; border-bottom: 2px solid #0f172a; padding-bottom: 6px; }
    h2 { font-size: 11pt; margin-top: 16px; color: #1e293b; border-bottom: 1px solid #cbd5e1; padding-bottom: 3px; }
    .meta { font-size: 9pt; color: #475569; margin-bottom: 14px; }
    .row { margin: 4px 0; }
    .label { font-weight: bold; display: inline-block; width: 160px; }
    .flag { color: #b91c1c; font-weight: bold; }
    .sig-box { margin-top: 12px; border: 1px solid #cbd5e1; padding: 10px; display: inline-block; }
    .sig-box img { max-height: 90px; display: block; }
  </style>
</head>
<body>
  <h1>Client Onboarding &amp; KYC Record</h1>
  <div class="meta">Reference ID: {{ record_id }} | Submitted (UTC): {{ submitted_at }}</div>

  <h2>1. Identity &amp; Contact</h2>
  <div class="row"><span class="label">Full Legal Name:</span> {{ data.fullName }}</div>
  <div class="row"><span class="label">Date of Birth:</span> {{ data.dob }}</div>
  <div class="row"><span class="label">Nationality:</span> {{ data.nationality }}</div>
  <div class="row"><span class="label">Email:</span> {{ data.email }}</div>
  <div class="row"><span class="label">Phone:</span> {{ data.phone }}</div>

  <h2>2. Previous Names</h2>
  {% if data.previousNames %}
    <ul>
      {% for n in data.previousNames %}
        <li>{{ n.fullName }} ({{ n.reason or 'Not specified' }})</li>
      {% endfor %}
    </ul>
  {% else %}
    <p>None declared.</p>
  {% endif %}

  <h2>3. Address History</h2>
  <ul>
    {% for a in data.addresses %}
      <li>{{ a.line1 }}, {{ a.postcode }} (Moved in: {{ a.moveInDate }})</li>
    {% endfor %}
  </ul>

  <h2>4. Referral &amp; Compliance</h2>
  <div class="row"><span class="label">Referral Source:</span> {{ data.referralSource }}</div>
  {% if data.referrerName %}
    <div class="row"><span class="label">Referrer Name:</span> {{ data.referrerName }}</div>
  {% endif %}
  <div class="row">
    <span class="label">PEP / Sanctions Flag:</span>
    {% if data.pepDeclared %}<span class="flag">YES — ESCALATE TO MLRO</span>{% else %}No{% endif %}
  </div>

  <h2>5. Client Declaration &amp; Signature</h2>
  <p>I confirm the information provided above is true and accurate and consent to electronic ID verification.</p>
  <div class="sig-box">
    <img src="{{ data.signatureDataUrl }}" alt="Client Signature" />
  </div>
</body>
</html>
""")


def send_resend_emails(
    record_id: str,
    client_name: str,
    client_email: str,
    pep_flagged: bool,
    pdf_bytes: bytes,
    pdf_hash: str,
):
    if not resend.api_key:
        print("RESEND_API_KEY not set — skipping email dispatch.")
        return

    filename = f"onboarding-{record_id[:8]}-{client_name.replace(' ', '_')}.pdf"

    # 1. Email Compliance / Your Inbox WITH the signed PDF attached
    resend.Emails.send({
        "from": FROM_EMAIL,
        "to": [COMPLIANCE_EMAIL],
        "subject": f"New Onboarding Pack: {client_name} ({record_id[:8]})",
        "html": (
            f"<p>A new client onboarding form has been submitted and signed.</p>"
            f"<ul>"
            f"<li><strong>Client:</strong> {client_name}</li>"
            f"<li><strong>Reference ID:</strong> {record_id}</li>"
            f"<li><strong>PEP Flag:</strong> {'YES — ESCALATE' if pep_flagged else 'No'}</li>"
            f"<li><strong>PDF SHA-256:</strong> <code>{pdf_hash}</code></li>"
            f"</ul>"
            f"<p>The signed PDF copy is attached.</p>"
        ),
        "attachments": [
            {
                "filename": filename,
                "content": list(pdf_bytes),  # Resend Python SDK accepts raw byte list
            }
        ],
    })

    # 2. High-risk escalation to MLRO (if flagged and different from compliance email)
    if pep_flagged and MLRO_EMAIL != COMPLIANCE_EMAIL:
        resend.Emails.send({
            "from": FROM_EMAIL,
            "to": [MLRO_EMAIL],
            "subject": f"[HIGH RISK / PEP] Escalation Required: {client_name}",
            "html": (
                f"<p>Client <strong>{client_name}</strong> (Ref: {record_id}) "
                f"declared a PEP/Sanctions flag. Please review the attached onboarding PDF immediately.</p>"
            ),
            "attachments": [
                {
                    "filename": filename,
                    "content": list(pdf_bytes),
                }
            ],
        })

    # 3. Confirmation receipt to the client (no sensitive KYC data attached)
    resend.Emails.send({
        "from": FROM_EMAIL,
        "to": [client_email],
        "subject": f"Onboarding Submission Received (Ref: {record_id[:8]})",
        "html": (
            f"<p>Hello {client_name},</p>"
            f"<p>Thank you for completing your onboarding form. "
            f"Your reference ID is <strong>{record_id}</strong>. Our team will be in touch shortly.</p>"
        ),
    })


@app.get("/health")
def health():
    return {"status": "ok"}


@app.post("/api/onboarding/submit")
async def submit_onboarding(payload: OnboardingSubmission, background_tasks: BackgroundTasks):
    record_id = str(uuid.uuid4())
    submitted_at = datetime.now(timezone.utc).isoformat()

    # 1. Generate PDF bytes off the main event loop
    html_str = PDF_TEMPLATE.render(record_id=record_id, submitted_at=submitted_at, data=payload)
    pdf_bytes = await asyncio.to_thread(lambda: HTML(string=html_str).write_pdf())
    pdf_hash = hashlib.sha256(pdf_bytes).hexdigest()

    # 2. Save structured record + PDF hash to PostgreSQL (if configured)
    if DATABASE_URL:
        try:
            with psycopg.connect(DATABASE_URL) as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        INSERT INTO client_onboarding
                            (id, full_name, date_of_birth, email, referral_source,
                             pep_flagged, raw_payload, pdf_path, pdf_sha256)
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                        """,
                        (
                            record_id,
                            payload.fullName,
                            payload.dob,
                            payload.email,
                            payload.referralSource,
                            payload.pepDeclared,
                            Jsonb(payload.model_dump()),
                            f"emailed:{record_id}",
                            pdf_hash,
                        ),
                    )
                conn.commit()
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"Database error: {exc}")

    # 3. Send emails asynchronously
    background_tasks.add_task(
        send_resend_emails,
        record_id,
        payload.fullName,
        payload.email,
        payload.pepDeclared,
        pdf_bytes,
        pdf_hash,
    )

    return {
        "status": "submitted",
        "record_id": record_id,
        "pdf_sha256": pdf_hash,
    }
