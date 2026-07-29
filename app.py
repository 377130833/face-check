"""Local-only registration/login demo. Production must use TLS, key-managed template
encryption, CSRF protection, rate limits, audit logs and server-side challenge tokens.
"""
from __future__ import annotations

import base64
import hmac
import os
import secrets
import sys
import threading
import time
from pathlib import Path

import cv2
import mysql.connector
import numpy as np
from flask import Flask, jsonify, redirect, render_template, request, session, url_for
from werkzeug.security import check_password_hash, generate_password_hash

HERE = Path(__file__).resolve().parent
ROOT = HERE
sys.path.insert(0, str(ROOT))
from src.inference import crop, infer, load_model  # noqa: E402


def load_env() -> None:
    for line in (HERE / ".env").read_text(encoding="utf-8").splitlines() if (HERE / ".env").exists() else []:
        if "=" in line and not line.lstrip().startswith("#"):
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip())


load_env()
app = Flask(__name__)
app.secret_key = os.getenv("FLASK_SECRET_KEY", "demo-only-change-this-secret")
app.config["SEND_FILE_MAX_AGE_DEFAULT"] = 0
DB = {"host": os.getenv("MYSQL_HOST", "127.0.0.1"), "port": int(os.getenv("MYSQL_PORT", "3306")), "user": os.getenv("MYSQL_USER", "root"), "password": os.getenv("MYSQL_PASSWORD", ""), "database": os.getenv("MYSQL_DATABASE", "test")}
DETECTOR_PATH = ROOT / "models" / "detector_quantized.onnx"
LIVENESS_PATH = ROOT / "models" / "best_model_quantized.onnx"
SFACE_PATH = HERE / "models" / "face_recognition_sface_2021dec.onnx"
# Initial values for this USB-camera demo. Calibrate with local real/spoof data before production.
# Balanced USB-camera profile. Tune these against locally collected real and attack
# samples before raising the matching or liveness thresholds in production.
ACCEPT_LOGIT, MIN_REAL_RATIO, FRAMES_REQUIRED, MATCH_THRESHOLD = 0.5, 0.67, 6, 0.32
detector = None
liveness_session = None
liveness_input = None
recognizer = None
face_mesh = None
INFERENCE_LOCK = threading.Lock()
MODEL_LOCK = threading.RLock()
DB_INIT_LOCK = threading.Lock()
database_initialized = False
LOGIN_ATTEMPTS: dict[tuple[str, str], list[float]] = {}
LOGIN_ATTEMPTS_LOCK = threading.Lock()
LOGIN_WINDOW_SECONDS = 300
LOGIN_MAX_FAILURES = 5
POSE_ORDER = ("center", "left", "right", "up", "down")
ACTION_LABELS = {"blink": "眨眼一次", "left": "将鼻尖移向画面左侧", "right": "将鼻尖移向画面右侧", "turn": "向任意一侧转头", "mouth": "张开嘴巴"}
HEAD_ACTIONS = ("left", "right")
DIRECTION_ACTIONS = ("left", "right")
# Mouth opening is materially more stable than blink detection across ordinary
# laptop cameras. Keep blink available for later hardware-specific calibration.
FACIAL_ACTIONS = ("mouth",)
CHALLENGE_TTL_SECONDS = 35
CHALLENGE_ACTION_SECONDS = 1.5


def db_connection(include_database=True):
    cfg = DB.copy()
    if not include_database:
        cfg.pop("database")
    return mysql.connector.connect(**cfg)


def init_database():
    global database_initialized
    if database_initialized:
        return
    with DB_INIT_LOCK:
        if database_initialized:
            return
        _init_database()
        database_initialized = True


def _init_database():
    conn = db_connection(False)
    cur = conn.cursor()
    cur.execute(f"CREATE DATABASE IF NOT EXISTS `{DB['database']}` CHARACTER SET utf8mb4")
    cur.close(); conn.close()
    conn = db_connection(); cur = conn.cursor()
    cur.execute("""CREATE TABLE IF NOT EXISTS users (
        id BIGINT PRIMARY KEY AUTO_INCREMENT, username VARCHAR(64) NOT NULL UNIQUE,
        password_hash VARCHAR(255) NOT NULL, face_template LONGBLOB NOT NULL,
        template_dim SMALLINT NOT NULL, created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""")
    cur.execute("""CREATE TABLE IF NOT EXISTS user_face_templates (
        id BIGINT PRIMARY KEY AUTO_INCREMENT, user_id BIGINT NOT NULL,
        pose VARCHAR(16) NOT NULL, face_template LONGBLOB NOT NULL,
        template_dim SMALLINT NOT NULL, created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
        UNIQUE KEY uq_user_pose (user_id, pose),
        CONSTRAINT fk_user_face_templates_user FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""")
    cur.execute("""CREATE TABLE IF NOT EXISTS auth_audit (
        id BIGINT PRIMARY KEY AUTO_INCREMENT, username VARCHAR(64) NULL,
        event VARCHAR(48) NOT NULL, detail VARCHAR(255) NULL,
        remote_addr VARCHAR(64) NULL, created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
        KEY idx_auth_audit_username_time (username, created_at),
        KEY idx_auth_audit_time (created_at)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""")
    conn.commit(); cur.close(); conn.close()


def audit_event(username: str | None, event: str, detail: str = "") -> None:
    """Best-effort local audit trail; audit failures must not break authentication."""
    try:
        conn = db_connection(); cur = conn.cursor()
        cur.execute(
            "INSERT INTO auth_audit(username,event,detail,remote_addr) VALUES(%s,%s,%s,%s)",
            (username, event, detail[:255], request.remote_addr),
        )
        conn.commit(); cur.close(); conn.close()
    except Exception:
        pass


def login_attempt_key(username: str) -> tuple[str, str]:
    return request.remote_addr or "unknown", username.lower()


def login_is_rate_limited(username: str) -> bool:
    now = time.time(); key = login_attempt_key(username)
    with LOGIN_ATTEMPTS_LOCK:
        failures = [item for item in LOGIN_ATTEMPTS.get(key, []) if now - item < LOGIN_WINDOW_SECONDS]
        LOGIN_ATTEMPTS[key] = failures
        return len(failures) >= LOGIN_MAX_FAILURES


def record_password_failure(username: str) -> None:
    with LOGIN_ATTEMPTS_LOCK:
        LOGIN_ATTEMPTS.setdefault(login_attempt_key(username), []).append(time.time())


def clear_password_failures(username: str) -> None:
    with LOGIN_ATTEMPTS_LOCK:
        LOGIN_ATTEMPTS.pop(login_attempt_key(username), None)


def get_detector():
    global detector
    if detector is None:
        with MODEL_LOCK:
            if detector is None:
                detector = cv2.FaceDetectorYN.create(str(DETECTOR_PATH), "", (320, 320), 0.85, 0.3, 5000)
    return detector


def models(require_liveness: bool):
    global detector, liveness_session, liveness_input, recognizer
    if recognizer is None:
        with MODEL_LOCK:
            if recognizer is None:
                if not SFACE_PATH.exists():
                    raise RuntimeError("缺少 SFace 模型。请运行 test\\download_models.ps1")
                get_detector()
                recognizer = cv2.FaceRecognizerSF.create(str(SFACE_PATH), "")
                if detector is None:
                    raise RuntimeError("无法加载人脸检测模型")
    if require_liveness and liveness_session is None:
        with MODEL_LOCK:
            if liveness_session is None:
                liveness_session, liveness_input = load_model(str(LIVENESS_PATH))
                if liveness_session is None:
                    raise RuntimeError("无法加载活体模型")


def get_face_mesh():
    """Load only the lightweight landmark model needed for enrollment feedback."""
    global face_mesh
    if face_mesh is None:
        with MODEL_LOCK:
            if face_mesh is None:
                import mediapipe as mp
                face_mesh = mp.solutions.face_mesh.FaceMesh(
                    static_image_mode=False, max_num_faces=1, refine_landmarks=False,
                    min_detection_confidence=0.6, min_tracking_confidence=0.6,
                )
    return face_mesh


def decode_image(value: str) -> np.ndarray:
    raw = base64.b64decode(value.split(",", 1)[-1])
    image = cv2.imdecode(np.frombuffer(raw, np.uint8), cv2.IMREAD_COLOR)
    if image is None:
        raise ValueError("无效的摄像头画面")
    return image


def face_and_embedding(
    image: np.ndarray, require_liveness: bool, min_face_size: int = 140,
) -> tuple[np.ndarray, float | None]:
    models(require_liveness)
    with INFERENCE_LOCK:
        face = detect_single_face(image, min_face_size=min_face_size)
        x, y, bw, bh = face[:4].astype(int)
        score = None
        if require_liveness:
            rgb = cv2.cvtColor(image, cv2.COLOR_BGR2RGB)
            live_crop = crop(rgb, (x, y, x + bw, y + bh), 1.6)
            logits = infer([live_crop], liveness_session, liveness_input, 128)[0]
            score = float(logits[0] - logits[1])
        feature = feature_from_face(image, face)
    return feature / (np.linalg.norm(feature) + 1e-8), score


def detect_single_face(image: np.ndarray, min_face_size: int = 140) -> np.ndarray:
    h, w = image.shape[:2]
    scale = min(1.0, 320.0 / max(w, h))
    work = image if scale == 1.0 else cv2.resize(image, (round(w * scale), round(h * scale)))
    detector.setInputSize((work.shape[1], work.shape[0]))
    _, faces = detector.detect(work)
    if faces is None or len(faces) != 1:
        raise ValueError("画面中必须且只能有一张清晰人脸")
    face = faces[0].copy()
    if scale != 1.0:
        face[:14] /= scale
    if min(face[2], face[3]) < min_face_size:
        raise ValueError("请靠近摄像头后重试")
    return face


def login_face_quality(image: np.ndarray, face: np.ndarray) -> float:
    """Reject frames where texture-based liveness and feature extraction are unreliable."""
    height, width = image.shape[:2]
    x, y, box_width, box_height = face[:4].astype(int)
    x1, y1 = max(0, x), max(0, y)
    x2, y2 = min(width, x + box_width), min(height, y + box_height)
    face_crop = image[y1:y2, x1:x2]
    if face_crop.size == 0:
        raise ValueError("人脸区域无效，请调整位置后重试")
    gray = cv2.cvtColor(face_crop, cv2.COLOR_BGR2GRAY)
    brightness = float(np.mean(gray))
    blur = float(cv2.Laplacian(gray, cv2.CV_64F).var())
    center_x, center_y = x + box_width / 2, y + box_height / 2
    if abs(center_x - width / 2) > width * 0.35 or abs(center_y - height / 2) > height * 0.35:
        raise ValueError("请将面部置于轮廓中央")
    if brightness < 42:
        raise ValueError("画面过暗，请补充正面光线")
    if brightness > 220:
        raise ValueError("画面过亮，请避开强光或逆光")
    if blur < 28:
        raise ValueError("画面模糊，请保持头部稳定")
    return min(box_width, box_height) + min(blur, 180) * 0.35


def feature_from_face(image: np.ndarray, face: np.ndarray) -> np.ndarray:
    aligned = recognizer.alignCrop(image, face)
    return recognizer.feature(aligned).astype(np.float32).reshape(-1)


def pose_from_image(
    image: np.ndarray, yaw_threshold: float = 0.20,
    min_face_size: int = 140, max_face_ratio: float = 0.72,
) -> tuple[str, float]:
    detector_model = get_detector()
    with INFERENCE_LOCK:
        h, w = image.shape[:2]
        scale = min(1.0, 320.0 / max(w, h))
        work = image if scale == 1.0 else cv2.resize(image, (round(w * scale), round(h * scale)))
        detector_model.setInputSize((work.shape[1], work.shape[0]))
        _, faces = detector_model.detect(work)
    if faces is None or len(faces) != 1:
        raise ValueError("请保持一张完整、清晰的人脸出现在画面中")
    face = faces[0].copy()
    if scale != 1.0:
        face[:14] /= scale
    x, y, face_width, face_height = face[:4]
    face_size = min(face_width, face_height)
    if face_size < min_face_size:
        raise ValueError("请稍微靠近摄像头")
    if face_size > min(w, h) * max_face_ratio:
        raise ValueError("请稍微远离摄像头")
    landmarks = face[4:14].reshape(5, 2)
    left_eye, right_eye, nose = landmarks[:3]
    eye_mid = (left_eye + right_eye) / 2
    eye_distance = float(np.linalg.norm(left_eye - right_eye))
    yaw = (nose[0] - eye_mid[0]) / (eye_distance / 2 + 1e-6)
    pitch = (nose[1] - eye_mid[1]) / (eye_distance + 1e-6)
    if yaw < -yaw_threshold: return "left", pitch
    if yaw > yaw_threshold: return "right", pitch
    if pitch < 0.48: return "up", pitch
    if pitch > 1.05: return "down", pitch
    return "center", pitch


def action_signals(image: np.ndarray) -> dict:
    mesh = get_face_mesh()
    with INFERENCE_LOCK:
        result = mesh.process(cv2.cvtColor(image, cv2.COLOR_BGR2RGB))
    if not result.multi_face_landmarks:
        raise ValueError("动作画面中未检测到人脸")
    p = result.multi_face_landmarks[0].landmark
    point = lambda i: np.array((p[i].x, p[i].y))
    dist = lambda a, b: float(np.linalg.norm(a - b))
    left = [point(i) for i in (33, 160, 158, 133, 153, 144)]
    right = [point(i) for i in (362, 385, 387, 263, 373, 380)]
    ear = ((dist(left[1], left[5]) + dist(left[2], left[4])) / (2 * dist(left[0], left[3]) + 1e-6) + (dist(right[1], right[5]) + dist(right[2], right[4])) / (2 * dist(right[0], right[3]) + 1e-6)) / 2
    left_center, right_center = np.mean(left, axis=0), np.mean(right, axis=0)
    yaw = (point(1)[0] - (left_center[0] + right_center[0]) / 2) / (dist(left_center, right_center) / 2 + 1e-6)
    mar = dist(point(13), point(14)) / (dist(point(78), point(308)) + 1e-6)
    return {"ear": ear, "yaw": yaw, "mar": mar}


def verify_actions(segments: list[list[str]], actions: list[str]) -> None:
    """Verify each server-ordered action against its own continuous frame segment."""
    if len(segments) != len(actions):
        raise ValueError("动作数据不完整，请重新进行人脸验证")
    for action, frames in zip(actions, segments):
        if not isinstance(frames, list) or len(frames) < 6:
            raise ValueError(f"“{ACTION_LABELS[action]}”的采集画面不足")
        # MediaPipe runs sequentially on CPU. Seven evenly spaced frames retain the
        # action signal while preventing a long browser burst from delaying login.
        if len(frames) > 7:
            indexes = np.linspace(0, len(frames) - 1, 7, dtype=int)
            frames = [frames[index] for index in indexes]
        if action in HEAD_ACTIONS:
            matched = 0
            for frame in frames:
                try:
                    pose, _ = pose_from_image(
                        decode_image(frame), yaw_threshold=0.12,
                        min_face_size=115, max_face_ratio=0.90,
                    )
                    matched += pose == action
                except ValueError:
                    continue
            # Two qualifying frames prevent a single detector glitch from passing,
            # while remaining usable with ordinary USB-camera frame rates.
            if matched < 2:
                raise ValueError(f"随机动作验证失败：请更明显地“{ACTION_LABELS[action]}”")
            continue

        signals = []
        for frame in frames:
            try:
                signals.append(action_signals(decode_image(frame)))
            except ValueError:
                continue
        if len(signals) < 6:
            raise ValueError(f"“{ACTION_LABELS[action]}”期间未保持清晰人脸")
        if action == "mouth":
            matched = max(item["mar"] for item in signals) >= 0.22
        else:
            ears = [item["ear"] for item in signals]
            closed_at = next((index for index, value in enumerate(ears) if value <= 0.16), None)
            matched = closed_at is not None and any(value >= 0.19 for value in ears[closed_at + 1:])
        if not matched:
            raise ValueError(f"随机动作验证失败：未完成“{ACTION_LABELS[action]}”")


def template_from_frames(frames: list[str], require_liveness: bool, required_frames: int) -> np.ndarray:
    if len(frames) < required_frames:
        raise ValueError(f"请连续采集 {required_frames} 帧画面")
    if require_liveness:
        return login_template_from_frames(frames[:required_frames])
    features, scores = [], []
    for frame in frames[:required_frames]:
        feature, score = face_and_embedding(decode_image(frame), require_liveness)
        features.append(feature)
        if score is not None:
            scores.append(score)
    if require_liveness:
        scores = np.asarray(scores)
        if np.median(scores) < ACCEPT_LOGIT or np.mean(scores >= ACCEPT_LOGIT) < MIN_REAL_RATIO:
            raise ValueError("活体检测未通过，请正对摄像头并使用真人")
    template = np.mean(features, axis=0).astype(np.float32)
    return template / (np.linalg.norm(template) + 1e-8)


def enrollment_templates(frames: list[str]) -> list[np.ndarray]:
    if len(frames) < len(POSE_ORDER):
        raise ValueError("请完成全部五个姿态的人脸录入")
    return [
        face_and_embedding(decode_image(frame), require_liveness=False, min_face_size=105)[0]
        for frame in frames[:len(POSE_ORDER)]
    ]


def login_template_from_frames(frames: list[str]) -> np.ndarray:
    """Quality-gated, batched liveness plus a two-frame identity template."""
    models(True)
    images = [decode_image(frame) for frame in frames]
    with INFERENCE_LOCK:
        candidates = []
        crops = []
        for image in images:
            face = detect_single_face(image, min_face_size=115)
            candidates.append((login_face_quality(image, face), image, face))
            x, y, bw, bh = face[:4].astype(int)
            rgb = cv2.cvtColor(image, cv2.COLOR_BGR2RGB)
            crops.append(crop(rgb, (x, y, x + bw, y + bh), 1.6))
        logits = infer(crops, liveness_session, liveness_input, 128)
    scores = np.asarray([float(item[0] - item[1]) for item in logits])
    median_score = float(np.median(scores))
    real_ratio = float(np.mean(scores >= ACCEPT_LOGIT))
    if median_score < ACCEPT_LOGIT or real_ratio < MIN_REAL_RATIO:
        raise ValueError(
            f"活体检测未通过（中位分数 {median_score:.2f}，通过帧 {real_ratio:.0%}）"
        )
    # Averaging the two clearest captures reduces a single-frame pose/blur outlier.
    with INFERENCE_LOCK:
        best = sorted(candidates, key=lambda item: item[0], reverse=True)[:2]
        features = [feature_from_face(image, face) for _, image, face in best]
    template = np.mean(features, axis=0).astype(np.float32)
    return template / (np.linalg.norm(template) + 1e-8)


def complete_login(username: str, encoded_template: str):
    template = np.frombuffer(base64.b64decode(encoded_template), dtype=np.float32)
    conn = db_connection(); cur = conn.cursor(dictionary=True)
    cur.execute("SELECT id,face_template,template_dim FROM users WHERE username=%s", (username,))
    user = cur.fetchone()
    if not user:
        cur.close(); conn.close()
        raise ValueError("用户不存在，请重新登录")
    cur.execute("SELECT face_template,template_dim FROM user_face_templates WHERE user_id=%s", (user["id"],))
    rows = cur.fetchall(); cur.close(); conn.close()
    stored_templates = [np.frombuffer(row["face_template"], dtype=np.float32, count=row["template_dim"]) for row in rows]
    if not stored_templates:
        stored_templates = [np.frombuffer(user["face_template"], dtype=np.float32, count=user["template_dim"])]
    similarity = max(float(np.dot(template, stored) / ((np.linalg.norm(template) * np.linalg.norm(stored)) + 1e-8)) for stored in stored_templates)
    if similarity < MATCH_THRESHOLD:
        audit_event(username, "face_match_failed", "similarity_below_threshold")
        raise PermissionError(f"人脸验证失败，相似度 {similarity:.3f} 未达到阈值")
    audit_event(username, "login_success", "face_verified")
    session.clear(); session["authenticated_user"] = username
    return jsonify(message="人脸验证通过", similarity=round(similarity, 3))


@app.get("/")
def index(): return redirect(url_for("login"))

@app.get("/register")
def register(): return render_template("register.html")

@app.get("/login")
def login(): return render_template("login.html")

@app.post("/api/register")
def api_register():
    data = request.get_json(force=True); username = data.get("username", "").strip(); password = data.get("password", "")
    if not username or len(username) > 64 or len(password) < 6:
        return jsonify(error="用户名不能为空且密码至少 6 位"), 400
    try:
        # Keep each registration pose as its own template; do not blur pose information by averaging only.
        templates = enrollment_templates(data.get("frames", [])); template = np.mean(templates, axis=0).astype(np.float32); template /= np.linalg.norm(template) + 1e-8; init_database()
        conn = db_connection(); cur = conn.cursor()
        cur.execute("INSERT INTO users(username,password_hash,face_template,template_dim) VALUES(%s,%s,%s,%s)", (username, generate_password_hash(password), template.tobytes(), template.size))
        user_id = cur.lastrowid
        cur.executemany("INSERT INTO user_face_templates(user_id,pose,face_template,template_dim) VALUES(%s,%s,%s,%s)", [(user_id, pose, item.tobytes(), item.size) for pose, item in zip(POSE_ORDER, templates)])
        conn.commit(); cur.close(); conn.close()
        return jsonify(message="注册成功，请登录")
    except mysql.connector.IntegrityError:
        return jsonify(error="用户名已存在"), 409
    except Exception as exc:
        return jsonify(error=str(exc)), 400


@app.post("/api/password-login")
def password_login():
    data = request.get_json(force=True); username = data.get("username", "").strip(); password = data.get("password", "")
    try:
        if login_is_rate_limited(username):
            audit_event(username, "password_rate_limited")
            return jsonify(error="尝试次数过多，请 5 分钟后再试"), 429
        init_database(); conn = db_connection(); cur = conn.cursor(dictionary=True)
        cur.execute("SELECT * FROM users WHERE username=%s", (username,)); user = cur.fetchone(); cur.close(); conn.close()
        if not user or not check_password_hash(user["password_hash"], password):
            record_password_failure(username)
            audit_event(username, "password_failed")
            return jsonify(error="用户名或密码错误"), 401
        clear_password_failures(username)
        # A three-step, server-randomized challenge has substantially more replay
        # resistance than a single generic turn plus one facial expression.
        actions = [secrets.choice(DIRECTION_ACTIONS), "mouth", secrets.choice(DIRECTION_ACTIONS)]
        secrets.SystemRandom().shuffle(actions)
        token = secrets.token_urlsafe(24)
        session.clear()
        session["pending_user"] = username
        session["challenge"] = actions
        session["challenge_token"] = token
        return jsonify(
            message="密码验证通过，请开始人脸验证",
            challenge=[ACTION_LABELS[action] for action in actions],
            challenge_token=token,
            action_seconds=CHALLENGE_ACTION_SECONDS,
        )
    except Exception as exc: return jsonify(error=str(exc)), 400


@app.post("/api/enrollment-frame")
def enrollment_frame():
    try:
        data = request.get_json(force=True)
        image = decode_image(data.get("frame", ""))
        pose, pitch = pose_from_image(image, yaw_threshold=0.14, min_face_size=105, max_face_ratio=0.90)
        target = data.get("target")
        if target == "center" and pose == "center":
            session["enrollment_center_pitch"] = float(pitch)
        baseline = session.get("enrollment_center_pitch")
        if baseline is not None and target in {"up", "down"}:
            if target == "up" and pitch < baseline - 0.06:
                pose = "up"
            elif target == "down" and pitch > baseline + 0.06:
                pose = "down"
        return jsonify(pose=pose)
    except Exception as exc:
        return jsonify(error=str(exc)), 400


@app.get("/api/enrollment-ready")
def enrollment_ready():
    try:
        get_detector()
        return jsonify(ready=True)
    except Exception as exc:
        return jsonify(error=str(exc)), 500


@app.get("/api/registration-template-ready")
def registration_template_ready():
    try:
        models(False)
        return jsonify(ready=True)
    except Exception as exc:
        return jsonify(error=str(exc)), 500


@app.get("/api/login-ready")
def login_ready():
    try:
        models(True)
        get_face_mesh()
        # Trigger ONNX's first-run setup before the user submits live frames.
        with INFERENCE_LOCK:
            infer([np.zeros((128, 128, 3), dtype=np.uint8)], liveness_session, liveness_input, 128)
        return jsonify(ready=True)
    except Exception as exc:
        return jsonify(error=str(exc)), 500


@app.get("/api/action-ready")
def action_ready():
    try:
        get_detector()
        return jsonify(ready=True)
    except Exception as exc:
        return jsonify(error=str(exc)), 500


@app.post("/api/verify-face")
def verify_face():
    username = session.get("pending_user")
    if not username: return jsonify(error="请先完成用户名和密码验证"), 401
    try:
        template = template_from_frames(request.get_json(force=True).get("frames", []), require_liveness=True, required_frames=FRAMES_REQUIRED)
        session["liveness_template"] = base64.b64encode(template.astype(np.float32).tobytes()).decode()
        # The action challenge starts only after the user can see it.  Model loading
        # and first-step liveness inference can take longer than the action window.
        session["challenge_issued_at"] = time.time()
        session["challenge_step"] = 0
        return jsonify(
            message="静默活体检测通过，请完成随机动作",
            challenge=[ACTION_LABELS[action] for action in session["challenge"]],
            challenge_actions=session["challenge"],
            challenge_token=session["challenge_token"],
            action_seconds=CHALLENGE_ACTION_SECONDS,
        )
    except Exception as exc: return jsonify(error=str(exc)), 400


@app.post("/api/verify-challenge-step")
def verify_challenge_step():
    username, actions, encoded = session.get("pending_user"), session.get("challenge"), session.get("liveness_template")
    data = request.get_json(force=True)
    supplied_token = data.get("challenge_token", "")
    expected_token = session.get("challenge_token", "")
    if not username or not actions or not encoded or not expected_token or not hmac.compare_digest(supplied_token, expected_token) or time.time() - session.get("challenge_issued_at", 0) > CHALLENGE_TTL_SECONDS:
        return jsonify(error="动作挑战已过期，请重新登录"), 401
    step = int(session.get("challenge_step", 0))
    if step < 0 or step >= len(actions):
        return jsonify(error="动作挑战状态无效，请重新登录"), 401
    try:
        verify_actions([data.get("frames", [])], [actions[step]])
        step += 1
        session["challenge_step"] = step
        session.modified = True
        if step < len(actions):
            return jsonify(completed=False, next_action=ACTION_LABELS[actions[step]], action_index=step)
        return complete_login(username, encoded)
    except PermissionError as exc:
        audit_event(username, "face_match_failed", "challenge_complete")
        return jsonify(error=str(exc)), 403
    except Exception as exc:
        audit_event(username, "challenge_step_failed", actions[step])
        return jsonify(error=str(exc)), 400


@app.post("/api/verify-challenge")
def verify_challenge():
    username, actions, encoded = session.get("pending_user"), session.get("challenge"), session.get("liveness_template")
    supplied_token = request.get_json(force=True).get("challenge_token", "")
    expected_token = session.get("challenge_token", "")
    if not username or not actions or not encoded or not expected_token or not hmac.compare_digest(supplied_token, expected_token) or time.time() - session.get("challenge_issued_at", 0) > CHALLENGE_TTL_SECONDS:
        return jsonify(error="动作挑战已过期，请重新登录"), 401
    try:
        verify_actions(request.get_json(force=True).get("segments", []), actions)
        return complete_login(username, encoded)
    except PermissionError as exc:
        return jsonify(error=str(exc)), 403
    except Exception as exc: return jsonify(error=str(exc)), 400


@app.get("/success")
def success():
    if not session.get("authenticated_user"): return redirect(url_for("login"))
    return render_template("success.html", username=session["authenticated_user"])


if __name__ == "__main__":
    try:
        models(True)
        with INFERENCE_LOCK:
            infer([np.zeros((128, 128, 3), dtype=np.uint8)], liveness_session, liveness_input, 128)
    except Exception as exc:
        print(f"登录模型预热失败：{exc}", flush=True)
    app.run(host="127.0.0.1", port=5000, debug=False)
