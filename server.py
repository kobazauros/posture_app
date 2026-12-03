"""Flask entrypoint for posture analysis uploads, sessions, and PDF delivery."""

from flask import Flask, request, jsonify, send_from_directory, abort, redirect
import base64
import os
import json
import logging
import time
import traceback
from threading import Lock
from datetime import datetime
try:
    from analyze import analyze_posture_gemini
except Exception as e:
    import traceback
    print("Error importing analyze_posture_gemini:")
    traceback.print_exc()
    # analysis backend is optional for endpoint testing; provide a stub
    def analyze_posture_gemini(images=None, patient_data=None):
        raise RuntimeError(f'analysis backend not available in test environment: {e}')

from service import generate_pdf_from_analysis, deliver_pdf_to_telegram
from security import claim_token, restore_session, validate_session
from database import save_draft_analysis, update_posture_analysis_photos, update_posture_analysis_result
from routes.auth_routes import auth_bp
from dotenv import load_dotenv

load_dotenv()

# static_folder=None: otherwise Flask exposes the whole project root under /static/
app = Flask(__name__, static_folder=None)
# 3-4 base64 photos per upload; anything bigger is rejected before it is parsed.
app.config['MAX_CONTENT_LENGTH'] = 60 * 1024 * 1024
logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')


# Per-client request limits: (max requests, window in seconds) per endpoint.
# In-memory and per process, which is enough for a single-process deployment.
_RATE_LIMITS = {
    '/session/claim': (20, 60),
    '/session/restore': (20, 60),
    '/session/close': (20, 60),
    '/user/register': (10, 60),
    '/form/save_draft': (30, 60),
    '/upload': (10, 60),
    '/debug/log': (30, 60),
}
_rate_hits = {}
_rate_lock = Lock()


def _client_ip():
    """Client address; behind nginx the real one is the last X-Forwarded-For entry."""
    forwarded = request.headers.get('X-Forwarded-For', '')
    if forwarded:
        return forwarded.split(',')[-1].strip()
    return request.remote_addr or 'unknown'


@app.before_request
def rate_limit():
    rule = _RATE_LIMITS.get(request.path)
    if not rule or request.method != 'POST':
        return None
    limit, window = rule
    now = time.monotonic()
    key = (request.path, _client_ip())
    with _rate_lock:
        hits = [t for t in _rate_hits.get(key, []) if now - t < window]
        if len(hits) >= limit:
            _rate_hits[key] = hits
            return jsonify({'status': 'error', 'message': 'Too many requests, try again later.'}), 429
        hits.append(now)
        _rate_hits[key] = hits
        if len(_rate_hits) > 10000:
            _rate_hits.clear()
    return None


def _one_line(value, max_len=100):
    """Form value as a single bounded line (it is written into key: value files)."""
    text = '' if value is None else str(value)
    return ' '.join(text.split())[:max_len]


def _int_arg(name, default, minimum=0, maximum=100):
    """Read a bounded integer query parameter (bad input falls back to default)."""
    try:
        value = int(request.args.get(name, default))
    except (TypeError, ValueError):
        return default
    return max(minimum, min(value, maximum))


@app.after_request
def add_header(response):
    """Cache static assets (CSS/JS/images/WASM); disable caching for API and HTML."""
    response.headers.setdefault('X-Content-Type-Options', 'nosniff')
    response.headers.setdefault('Referrer-Policy', 'no-referrer')
    response.headers.setdefault('X-Frame-Options', 'SAMEORIGIN')
    content_type = response.content_type or ''
    if app.debug:
        response.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
        response.headers['Pragma'] = 'no-cache'
        response.headers['Expires'] = '0'
        return response

    if 'text/html' in content_type:
        # HTML must always be revalidated: it carries the ?v= versions of JS/CSS,
        # so a cached page keeps loading old scripts after a deploy.
        # send_from_directory sets ETag/Last-Modified, so unchanged pages are a cheap 304.
        response.headers['Cache-Control'] = 'no-cache'
    elif any(ct in content_type for ct in ['text/css', 'javascript', 'image/', 'font/', 'application/wasm']):
        response.headers['Cache-Control'] = 'public, max-age=3600, stale-while-revalidate=86400'
    else:
        response.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
        response.headers['Pragma'] = 'no-cache'
        response.headers['Expires'] = '0'
    return response

logger = logging.getLogger(__name__)
BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# Папка для хранения результатов
UPLOAD_FOLDER = os.path.join(BASE_DIR, 'received_photos')
os.makedirs(UPLOAD_FOLDER, exist_ok=True)

RESULTS_FOLDER = os.path.join(BASE_DIR, 'results')
os.makedirs(RESULTS_FOLDER, exist_ok=True)


def _flip_jpeg_to_data_url(img_data):
    """Return a horizontally flipped copy of JPEG bytes as a data URL."""
    from io import BytesIO
    from PIL import Image, ImageOps
    out = BytesIO()
    ImageOps.mirror(Image.open(BytesIO(img_data)).convert('RGB')).save(out, format='JPEG', quality=90)
    return "data:image/jpeg;base64," + base64.b64encode(out.getvalue()).decode('utf-8')

# Раздача фронтенда
@app.route('/')
def index():
    """Serve the main client application."""
    import time
    start = time.time()
    res = send_from_directory('.', 'index.html')
    elapsed = time.time() - start
    logger.info(f"Served index.html in {elapsed*1000:.2f}ms")
    return res

# Регистрируем роуты авторизации и работы с БД
app.register_blueprint(auth_bp)

# Раздача CSS и JS
# Only frontend assets are public. Everything else in the project root
# (.env, results/, received_photos/, .git/, *.py, ...) must never be served.
PUBLIC_EXTENSIONS = {'.html', '.js', '.css', '.png', '.jpg', '.jpeg', '.svg', '.ico', '.webp'}
PUBLIC_FILES = {'manifest.json'}
PUBLIC_DIRS = {'manual'}
# Leftover prototypes in the project root that must not be served.
PRIVATE_FILES = {'test.html', 'style_old.css'}


def _is_public_asset(path):
    parts = path.split('/')
    if any(not part or part.startswith('.') for part in parts):
        return False
    if len(parts) > 1 and parts[0] not in PUBLIC_DIRS:
        return False
    name = parts[-1]
    if len(parts) == 1 and name in PRIVATE_FILES:
        return False
    return name in PUBLIC_FILES or os.path.splitext(name)[1].lower() in PUBLIC_EXTENSIONS


@app.route('/<path:path>')
def static_files(path):
    """Serve whitelisted frontend assets from the project root."""
    if not _is_public_asset(path):
        abort(404)
    return send_from_directory(BASE_DIR, path)


@app.route('/debug/log', methods=['POST'])
def debug_log():
    """Receive debug logs from clients and append them to a server-side file.

    This helps debugging issues when users can't open DevTools on their device.
    """
    data = request.get_json(silent=True) or {}
    # Only logged-in users may write to the server log, and entries are size-capped:
    # an open endpoint here lets anyone fill the disk or forge log lines.
    session_id = data.get('session_id')
    if not validate_session(session_id):
        return jsonify({'status': 'error'}), 403
    event = str(data.get('event'))[:200]
    payload = json.dumps(data.get('payload'), ensure_ascii=False, default=str)[:2000]
    ts = datetime.now().isoformat()
    try:
        fname = os.path.join(RESULTS_FOLDER, 'client_debug_logs.txt')
        if os.path.exists(fname) and os.path.getsize(fname) > 5 * 1024 * 1024:
            return jsonify({'status': 'ok'})  # log full: drop silently
        with open(fname, 'a', encoding='utf-8') as f:
            # Session/client identifiers are deliberately not stored in the log.
            entry = {'ts': ts, 'event': event, 'payload': payload}
            f.write(json.dumps(entry, ensure_ascii=False) + '\n')
    except Exception as e:
        logger.warning('Failed to write debug log: %s', e)
    return jsonify({'status': 'ok'})

@app.route('/form/save_draft', methods=['POST'])
def save_draft():
    """Save form data as a draft before uploading photos."""
    data = request.json or {}
    session_id = data.get('session_id')
    client_id = data.get('client_id')
    token = data.get('token')
    
    uid = validate_session(session_id)
    if not uid and client_id:
        uid, session_id = restore_session(client_id)
    if not uid and token:
        uid, session_id = claim_token(token, client_id=client_id)
    
    if not uid:
        return jsonify({'status': 'error', 'message': 'Session expired or missing.'}), 403
        
    user_data = data.get('user_data', {})
    age = user_data.get('age')
    weight = user_data.get('weight')
    height = user_data.get('height')
    gender = user_data.get('gender')
    analysis_type = user_data.get('analysis_type', 'basic')
    patient_first_name = user_data.get('patient_first_name')
    patient_last_name = user_data.get('patient_last_name')
    
    logger.info(f"save_draft payload for {uid}: age={age}, weight={weight}, height={height}, gender={gender}")
    
    try:
        analysis_id = save_draft_analysis(uid, age, weight, height, gender, analysis_type, patient_first_name, patient_last_name)
        if analysis_id is not None:
            return jsonify({'status': 'success', 'analysis_id': analysis_id})
        else:
            return jsonify({'status': 'error', 'message': 'Failed to save draft: returned None'}), 500
    except Exception as e:
        logger.exception('save_draft failed for %s: %s', uid, e)
        return jsonify({'status': 'error', 'message': 'Failed to save draft'}), 500

# ПРИЕМНИК: АНКЕТА + ФОТО
@app.route('/upload', methods=['POST'])
def upload():
    """Receive form data and photos, run analysis, and save the report."""
    data = request.json
    if not data:
        logger.warning('Upload request received without JSON body')
        return jsonify({'status': 'error', 'message': 'No data'}), 400

    logger.info("UPLOAD request: has_session=%s, has_client_id=%s, has_token=%s", bool(data.get('session_id')), bool(data.get('client_id')), bool(data.get('token')))

    session_id = data.get('session_id')
    client_id = data.get('client_id')
    token = data.get('token')
    uid = validate_session(session_id)
    if not uid and client_id:
        uid, session_id = restore_session(client_id)
    if not uid and token:
        uid, session_id = claim_token(token, client_id=client_id)
    if not uid:
        return jsonify({'status': 'error', 'message': 'Session expired or missing. Request a new Telegram link.'}), 403

    info = data.get('user_data') or {}
    if not isinstance(info, dict):
        info = {}
    images = data.get('images') or []
    orientations = data.get('orientations') or []
    if not isinstance(images, list) or not isinstance(orientations, list):
        return jsonify({'status': 'error', 'message': 'Invalid payload'}), 400
    analysis_id = data.get('analysis_id')
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")

    # Accept either 3 images (solo) or 4 images (with helper / back view)
    if len(images) not in (3, 4):
        logger.warning('Upload rejected for user_id=%s: expected 3 or 4 images, got %s', uid, len(images))
        return jsonify({
            'status': 'error',
            'message': '3 or 4 images are required for posture analysis.'
        }), 400
    
    # 1. Сохраняем анкету в .txt
    # Получаем данные специалиста/пациента из базы для отчета
    import database
    user = database.get_user_by_telegram_id(uid)
    if user:
        user_first = user.get('first_name') or ''
        user_last = user.get('last_name') or ''
        user_role = user.get('role') or ''
    else:
        user_first = ''
        user_last = ''
        user_role = ''

    is_offline = (user_role == 'specialist-approved')
    
    if is_offline:
        client_first = info.get('patient_first_name', '')
        client_last = info.get('patient_last_name', '')
        specialist_first = user_first
        specialist_last = user_last
    else:
        client_first = user_first
        client_last = user_last
        specialist_first = ''
        specialist_last = ''

    # Photos shot as a mirror reflection (client, rear camera) have left and right
    # swapped. They are stored and shown in the report as shot; only the copy sent
    # to the model is flipped back, so the analysis sees a true image.
    mirrored_flags = [
        bool(orientations[i].get('mirrored')) if i < len(orientations) and isinstance(orientations[i], dict) else False
        for i in range(len(images))
    ]

    info_filename = f"{uid}_{ts}_data.txt"
    analysis_result = None
    analysis_error = None
    pdf_report = None
    try:
        with open(os.path.join(UPLOAD_FOLDER, info_filename), 'w', encoding='utf-8') as f:
            f.write(f"User ID: {uid}\n")
            f.write(f"Is Offline: {is_offline}\n")
            f.write(f"Client First: {_one_line(client_first)}\n")
            f.write(f"Client Last: {_one_line(client_last)}\n")
            f.write(f"Specialist First: {_one_line(specialist_first)}\n")
            f.write(f"Specialist Last: {_one_line(specialist_last)}\n")
            f.write(f"Age: {_one_line(info.get('age', ''), 10)}\n")
            f.write(f"Weight: {_one_line(info.get('weight', ''), 10)}\n")
            f.write(f"Height: {_one_line(info.get('height', ''), 10)}\n")
            f.write(f"Gender: {_one_line(info.get('gender', ''), 20)}\n")
            f.write(f"Mirrored: {any(mirrored_flags)}\n")
    except Exception as e:
        print(f"Ошибка при записи текстового файла: {e}")
    
    # 2. Сохраняем фотографии в .jpg
    saved_photos = []
    analysis_images = []
    for i, img_base64 in enumerate(images):
        try:
            if "," in img_base64:
                encoded = img_base64.split(",", 1)[1]
            else:
                encoded = img_base64
            
            img_data = base64.b64decode(encoded)
            
            pitch = orientations[i].get('pitch') if i < len(orientations) and orientations[i] else None
            roll = orientations[i].get('roll') if i < len(orientations) and orientations[i] else None
            
            if pitch is not None and roll is not None and (abs(pitch) > 0.5 or abs(roll) > 0.5):
                try:
                    import cv2
                    import numpy as np
                    from perspective_utils import correct_image_perspective, get_camera_matrix
                    np_arr = np.frombuffer(img_data, np.uint8)
                    img_cv = cv2.imdecode(np_arr, cv2.IMREAD_COLOR)
                    if img_cv is not None:
                        h, w = img_cv.shape[:2]
                        _, K = get_camera_matrix(w, h, focal_35mm=26.0)
                        corrected_cv = correct_image_perspective(img_cv, pitch, roll, K)
                        
                        success, buffer = cv2.imencode('.jpg', corrected_cv, [cv2.IMWRITE_JPEG_QUALITY, 90])
                        if success:
                            img_data = buffer.tobytes()
                            images[i] = "data:image/jpeg;base64," + base64.b64encode(img_data).decode('utf-8')
                except Exception as e:
                    logger.warning("Failed to unwarp image: %s", e)
            
            filename = f"{uid}_{ts}_photo_{i+1}.jpg"
            filepath = os.path.join(UPLOAD_FOLDER, filename)
            
            with open(filepath, 'wb') as f:
                f.write(img_data)
                
            # Если есть ориентация для этого фото, запишем её в EXIF UserComment
            if i < len(orientations) and orientations[i]:
                try:
                    import piexif
                    pitch = orientations[i].get('pitch')
                    roll = orientations[i].get('roll')
                    if pitch is not None and roll is not None:
                        try:
                            exif_dict = piexif.load(filepath)
                        except Exception:
                            exif_dict = {"0th": {}, "Exif": {}, "GPS": {}, "1st": {}, "Interop": {}}
                        
                        if "Exif" not in exif_dict or exif_dict["Exif"] is None:
                            exif_dict["Exif"] = {}
                            
                        # Изображение уже выровнено, поэтому pitch=0, roll=0. 
                        # Сохраним оригинальные углы для отладки.
                        data_json = json.dumps({"pitch": 0.0, "roll": 0.0, "original_pitch": pitch, "original_roll": roll, "mirrored": mirrored_flags[i]})
                        user_comment = b"ASCII\0\0\0" + data_json.encode('utf-8')
                        exif_dict["Exif"][piexif.ExifIFD.UserComment] = user_comment  # type: ignore
                        exif_bytes = piexif.dump(exif_dict)
                        piexif.insert(exif_bytes, filepath)
                except ImportError:
                    logger.warning("piexif not installed. Cannot save orientation to EXIF.")
                except Exception as e:
                    logger.warning("Failed to save EXIF orientation: %s", e)
            saved_photos.append(filename)
            analysis_images.append(_flip_jpeg_to_data_url(img_data) if mirrored_flags[i] else images[i])
        except Exception as e:
            print(f"Ошибка при сохранении изображения {i}: {e}")

    if len(saved_photos) not in (3, 4):
        return jsonify({
            'status': 'error',
            'message': f'Failed to save all images. Saved: {len(saved_photos)} of expected 3 or 4.'
        }), 500

    if analysis_id:
        # Only the uploader's own analysis record may be updated; a foreign or
        # unknown id is ignored so the rest of the upload still works.
        if not update_posture_analysis_photos(analysis_id, len(saved_photos), saved_photos, ts, author_id=uid):
            logger.warning('Ignoring analysis_id=%s not owned by user_id=%s', analysis_id, uid)
            analysis_id = None

    # 3. Анализируем осанку через Gemini и сохраняем результат
    analysis_result = None
    analysis_error = None
    pdf_report = None
    try:
        analysis_result = analyze_posture_gemini(images=analysis_images, patient_data=info)
        analysis_filename = f"{uid}_{ts}_analysis.json"
        logger.info('Analysis completed for user_id=%s', uid)

        # Основная копия рядом с медиафайлами
        with open(os.path.join(UPLOAD_FOLDER, analysis_filename), 'w', encoding='utf-8') as f:
            json.dump(analysis_result, f, ensure_ascii=False, indent=2)

        # Параллельная копия в results для последующей интеграции доставки
        with open(os.path.join(RESULTS_FOLDER, analysis_filename), 'w', encoding='utf-8') as f:
            json.dump(analysis_result, f, ensure_ascii=False, indent=2)
            
        if analysis_id:
            update_posture_analysis_result(analysis_id, analysis_result, 'analyzed', author_id=uid)
        
        # Generate PDF report from the analysis results
        try:
            pdf_path = generate_pdf_from_analysis(uid, ts)
            logger.info('PDF report generated successfully for user_id=%s: %s', uid, pdf_path)
            pdf_report = pdf_path

            # Delegate delivery to service helper (non-blocking)
            try:
                delivered = deliver_pdf_to_telegram(pdf_path, uid)
                if delivered:
                    logger.info('PDF sent to Telegram for user_id=%s', uid)
                else:
                    logger.info('PDF delivery skipped/failed for user_id=%s', uid)
            except Exception as deliver_err:
                logger.warning('PDF delivery helper failed for user_id=%s: %s', uid, str(deliver_err))

        except Exception as pdf_err:
            logger.warning('Failed to generate PDF report for user_id=%s: %s', uid, str(pdf_err))
            # Don't fail the entire upload if PDF generation fails
            
    except Exception as e:
        analysis_error = str(e)
        logger.exception('Gemini analysis failed for user_id=%s: %s', uid, analysis_error)
        traceback.print_exc()
        error_filename = f"{uid}_{ts}_analysis_error.json"
        error_payload = {
            'user_id': uid,
            'timestamp': ts,
            'status': 'error',
            'message': analysis_error,
        }
        with open(os.path.join(UPLOAD_FOLDER, error_filename), 'w', encoding='utf-8') as f:
            json.dump(error_payload, f, ensure_ascii=False, indent=2)
        with open(os.path.join(RESULTS_FOLDER, error_filename), 'w', encoding='utf-8') as f:
            json.dump(error_payload, f, ensure_ascii=False, indent=2)
            
        if analysis_id:
            update_posture_analysis_result(analysis_id, {'error': analysis_error}, 'error', author_id=uid)
            
    logger.info('Upload processed for user_id=%s, saved_photos=%s, analysis_ok=%s', uid, len(saved_photos), analysis_result is not None)
    return jsonify({
        'status': 'success',
        'saved_count': len(saved_photos),
        'analysis': analysis_result,
        'analysis_error': 'Analysis failed' if analysis_error else None,
        'pdf_report': bool(pdf_report),
    })



import database
def get_user_from_request(req):
    session_id = req.headers.get('Authorization')
    if not session_id and req.is_json:
        session_id = req.json.get('session_id')
    if not session_id:
        session_id = req.args.get('session_id')
        
    if not session_id:
        return None
        
    uid = validate_session(session_id)
    if not uid:
        return None
        
    user = database.get_user_by_telegram_id(str(uid))
    return user

# --- SPECIALIST CABINET ROUTES ---


@app.route('/specialist')
def specialist_dashboard():
    """Serves the specialist dashboard HTML page."""
    return send_from_directory('.', 'specialist.html')

@app.route('/api/specialist/clients', methods=['GET'])
def api_specialist_clients():
    user = get_user_from_request(request)
    if not user or user.get('role') not in ['specialist-approved']:
        return jsonify({'error': 'Unauthorized'}), 401
        
    query = request.args.get('query', '')[:100]
    limit = _int_arg('limit', 20, 1, 100)
    offset = _int_arg('offset', 0, 0, 100000)
    
    specialist_id = user['telegram_id']
    clients = database.search_specialist_clients(specialist_id, query, limit, offset)
    return jsonify({'clients': clients})

@app.route('/api/specialist/client_history', methods=['GET'])
def api_specialist_client_history():
    user = get_user_from_request(request)
    if not user or user.get('role') not in ['specialist-approved']:
        return jsonify({'error': 'Unauthorized'}), 401
        
    author_id = request.args.get('author_id')
    first_name = request.args.get('first_name', '')
    last_name = request.args.get('last_name', '')
    
    if not author_id:
        return jsonify({'error': 'Missing author_id'}), 400
        
    specialist_id = user['telegram_id']
    history = database.get_client_history(specialist_id, author_id, first_name, last_name)
    return jsonify({'history': history})

@app.route('/api/specialist/pool', methods=['GET'])
def api_specialist_pool():
    user = get_user_from_request(request)
    if not user or user.get('role') not in ['specialist-approved']:
        return jsonify({'error': 'Unauthorized'}), 401
        
    limit = _int_arg('limit', 20, 1, 100)
    offset = _int_arg('offset', 0, 0, 100000)

    pool = database.get_premium_pool(limit, offset)
    return jsonify({'pool': pool})

@app.route('/api/specialist/analyses/<int:analysis_id>/assign', methods=['POST'])
def api_assign_analysis(analysis_id):
    user = get_user_from_request(request)
    if not user or user.get('role') not in ['specialist-approved']:
        return jsonify({'error': 'Unauthorized'}), 401
        
    assigned = database.assign_analysis(analysis_id, user['telegram_id'])
    if assigned:
        return jsonify({'success': True})
    if assigned is False:
        return jsonify({'error': 'Заявка уже взята другим специалистом или недоступна'}), 409
    return jsonify({'error': 'Failed to assign analysis'}), 500

@app.route('/api/specialist/analyses/<int:analysis_id>/recommendations', methods=['PUT'])
def api_update_recommendations(analysis_id):
    user = get_user_from_request(request)
    if not user or user.get('role') not in ['specialist-approved']:
        return jsonify({'error': 'Unauthorized'}), 401
        
    data = request.json
    if not data or 'recommendations' not in data:
        return jsonify({'error': 'Missing recommendations'}), 400
        
    updated = database.update_recommendations(analysis_id, data['recommendations'], user['telegram_id'])
    if updated:
        return jsonify({'success': True})
    if updated is False:
        return jsonify({'error': 'Analysis not found or not assigned to you'}), 404
    return jsonify({'error': 'Failed to update recommendations'}), 500

if __name__ == '__main__':
    # Запуск на порту 8001. Только локально: снаружи сайт доступен через nginx.
    # Для теста с телефона в локальной сети можно задать FLASK_HOST=0.0.0.0.
    host = os.getenv('FLASK_HOST', '127.0.0.1')
    app.run(host=host, port=8001, debug=False, use_reloader=False)
