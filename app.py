import hmac
import io
import os
import time
import uuid
from collections import deque
from functools import wraps

import requests
from flask import Flask, abort, jsonify, redirect, render_template, request, send_file, session, url_for
from PIL import Image, ImageColor, ImageOps, UnidentifiedImageError

app = Flask(__name__)
app.secret_key = os.environ.get('SESSION_SECRET', os.urandom(32))
app.config.update(MAX_CONTENT_LENGTH=10 * 1024 * 1024, SESSION_COOKIE_HTTPONLY=True,
                  SESSION_COOKIE_SAMESITE='Lax', SESSION_COOKIE_SECURE=True)
Image.MAX_IMAGE_PIXELS = 25_000_000
API = 'https://api.photofig.com/v1'
login_attempts = deque()


def compose_image(image, options, background='solid', color='#ffffff', color2='#ffffff'):
    image = ImageOps.exif_transpose(image).convert('RGBA')
    if options:
        width, height, mode, padding = options
        bounds = image.getchannel('A').getbbox()
        if not bounds:
            raise ValueError('empty cutout')
        image = image.crop(bounds)
        inner_width = max(1, round(width * (1 - 2 * padding / 100)))
        inner_height = max(1, round(height * (1 - 2 * padding / 100)))
        if mode == 'fill':
            image = ImageOps.fit(image, (inner_width, inner_height), method=Image.Resampling.LANCZOS)
        else:
            image = ImageOps.contain(image, (inner_width, inner_height), method=Image.Resampling.LANCZOS)
        size = (width, height)
        position = ((width - image.width) // 2, (height - image.height) // 2)
    else:
        size, position = image.size, (0, 0)
    if background == 'transparent':
        canvas = Image.new('RGBA', size, (0, 0, 0, 0))
    elif background == 'gradient':
        ramp = Image.linear_gradient('L').resize(size)
        canvas = ImageOps.colorize(ramp, color, color2).convert('RGBA')
    else:
        canvas = Image.new('RGBA', size, color)
    canvas.alpha_composite(image, position)
    return canvas


def protected(fn):
    @wraps(fn)
    def wrapped(*args, **kwargs):
        if not session.get('authenticated'):
            abort(401)
        return fn(*args, **kwargs)
    return wrapped


@app.get('/')
def index():
    return render_template('index.html', authenticated=session.get('authenticated', False))


@app.get('/login')
def login_page():
    return redirect(url_for('index'))


@app.post('/login')
def login():
    now = time.monotonic()
    while login_attempts and login_attempts[0] < now - 60:
        login_attempts.popleft()
    if len(login_attempts) >= 10:
        return render_template('index.html', authenticated=False, error='For mange forsøk. Vent ett minutt.'), 429
    login_attempts.append(now)
    password = os.environ.get('APP_PASSWORD', '')
    if not password or not hmac.compare_digest(request.form.get('password', ''), password):
        return render_template('index.html', authenticated=False, error='Feil passord.'), 401
    session.clear()
    session['authenticated'] = True
    return redirect(url_for('index'))


@app.post('/process')
@protected
def process():
    key = os.environ.get('PHOTOFIG_API_KEY')
    if not key:
        return jsonify(error='API-nøkkelen er ikke konfigurert.'), 503
    options = None
    background = request.form.get('background', 'solid')
    color, color2 = request.form.get('color', '#ffffff'), request.form.get('color2', '#ffffff')
    export = request.form.get('format', 'png')
    shadow = request.form.get('shadow', 'off')
    try:
        if background not in ('solid', 'transparent', 'gradient') or export not in ('png', 'jpeg', 'webp') or shadow not in ('off', 'on') or (background == 'transparent' and export == 'jpeg'):
            raise ValueError('invalid options')
        ImageColor.getrgb(color); ImageColor.getrgb(color2)
    except ValueError:
        return jsonify(error='Kontroller bakgrunn og filformat. Gjennomsiktig bakgrunn krever PNG eller WebP.'), 400
    if request.form.get('resize') == 'on':
        try:
            width, height = int(request.form['width']), int(request.form['height'])
            padding = int(request.form['padding'])
            mode = request.form['mode']
            if not (100 <= width <= 4096 and 100 <= height <= 4096 and 0 <= padding <= 45 and mode in ('fit', 'fill')):
                raise ValueError('invalid options')
            options = (width, height, mode, padding)
        except (ValueError, KeyError):
            return jsonify(error='Kontroller størrelsen og luft rundt produktet.'), 400
    file = request.files.get('image')
    if not file:
        return jsonify(error='Velg et bilde først.'), 400
    data = file.read()
    try:
        with Image.open(io.BytesIO(data)) as source:
            if source.format not in ('PNG', 'JPEG', 'WEBP'):
                raise ValueError('format')
            source.verify()
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError):
        return jsonify(error='Velg en gyldig JPG-, PNG- eller WebP-fil.'), 400
    headers = {'Authorization': f'Bearer {key}', 'X-Idempotency-Key': str(uuid.uuid4()), 'Prefer': 'wait=60'}
    try:
        tool = 'ai-shadows' if shadow == 'on' else 'mask'
        response = requests.post(f'{API}/tools/{tool}/edit', headers=headers,
                                 files={'image': (file.filename or 'image', data)}, timeout=75)
        if response.status_code == 402:
            return jsonify(error='PhotoFig-kvoten er brukt opp.'), 402
        if response.status_code == 429:
            return jsonify(error='For mange forespørsler. Vent litt og prøv igjen.'), 429
        response.raise_for_status()
        job = response.json()
        job_id = job.get('id', '')
        deadline = time.monotonic() + 90
        while job.get('status') in ('queued', 'processing') and time.monotonic() < deadline:
            time.sleep(2)
            poll = requests.get(f'{API}/jobs/{job_id}', headers={'Authorization': f'Bearer {key}'}, timeout=15)
            poll.raise_for_status()
            job = poll.json()
        if job.get('status') != 'completed' or not job.get('resultUrl'):
            return jsonify(error='Behandlingen ble ikke ferdig. Prøv igjen senere.'), 502
        result = requests.get(job['resultUrl'], timeout=30)
        result.raise_for_status()
        with Image.open(io.BytesIO(result.content)) as image:
            white = compose_image(image, options, background, color, color2)
            output = io.BytesIO()
            if export == 'jpeg': white = white.convert('RGB')
            white.save(output, format={'png': 'PNG', 'jpeg': 'JPEG', 'webp': 'WEBP'}[export], **({'quality': 95} if export != 'png' else {}))
        output.seek(0)
        return send_file(output, mimetype={'png': 'image/png', 'jpeg': 'image/jpeg', 'webp': 'image/webp'}[export], download_name='bilde.' + ('jpg' if export == 'jpeg' else export))
    except (requests.RequestException, ValueError, KeyError, OSError):
        return jsonify(error='Kunne ikke behandle bildet. Prøv igjen senere.'), 502


@app.errorhandler(413)
def too_large(_error):
    return jsonify(error='Bildet er for stort. Maksimal størrelse er 10 MB.'), 413
