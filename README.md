# Face Check

Local Flask/MySQL face registration and login demo for an intranet environment.

The flow is: password check, quality-gated passive liveness, random action challenge,
and one-to-one face comparison. This demo is suitable for internal testing only. A
standard RGB webcam cannot reliably defeat all video replay or virtual-camera attacks.

## Included

- Local MySQL schema creation and audit records
- Five-pose face enrollment
- SFace feature extraction and one-to-one comparison
- Passive anti-spoofing and server-verified random actions
- Chinese webcam guidance for enrollment and login

## Requirements

- Windows 10/11 or Linux
- Python 3.10 recommended
- MySQL 8.0 or compatible MySQL service
- A webcam supported by the browser

## Start

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item .env.example .env
python app.py
```

Edit `.env` with the local MySQL connection settings before first use. The application
creates the configured database and tables automatically. Open
`http://127.0.0.1:5000/register` to register a test user.

## Models

The repository includes the required ONNX files in `models/`:

- `detector_quantized.onnx`: YuNet face detector
- `best_model_quantized.onnx`: passive anti-spoof model
- `face_recognition_sface_2021dec.onnx`: SFace recognition model

## Security Notes

Do not use the default `FLASK_SECRET_KEY` outside of local testing. Treat face
templates as sensitive personal information: restrict database access, encrypt
backups, retain audit logs, and obtain user consent. For a production system that
must resist high-quality phone replay, use a vendor SDK with RGB+NIR or depth hardware.
