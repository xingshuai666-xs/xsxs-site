"""
共享中心 - 多功能工具平台（Linux 服务器版）

相对原 Windows 版的改动：
  1. UPLOAD_FOLDER 由写死的 D:\\... 改为项目内 file_library/，可用环境变量覆盖
  2. 移除「视频语音转文字」全部功能（依赖 Windows 上的 faster-whisper 环境）
  3. 移除随原功能引入的 threading / subprocess / uuid / shutil 依赖
  4. 新增 /healthz 健康检查端点，便于 systemd 与部署后的连通性验证
"""
import os
import re
import json
import time
import logging
from datetime import datetime
from flask import Flask, render_template, request, jsonify, url_for, send_from_directory, Response

# ================== 配置 ==================
BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# 文件库目录：默认项目内 file_library/，可用环境变量 UPLOAD_FOLDER 覆盖
UPLOAD_FOLDER = os.environ.get('UPLOAD_FOLDER', os.path.join(BASE_DIR, 'file_library'))

TEXT_STORAGE = os.path.join(BASE_DIR, 'shared_text.json')
WEBSITES_STORAGE = os.path.join(BASE_DIR, 'websites.json')
PREFIXES_STORAGE = os.path.join(BASE_DIR, 'url_prefixes.json')
FILE_METADATA_STORAGE = os.path.join(BASE_DIR, 'file_metadata.json')

os.makedirs(UPLOAD_FOLDER, exist_ok=True)

app = Flask(__name__)
app.config['UPLOAD_FOLDER'] = UPLOAD_FOLDER
app.config['MAX_FILE_AGE_DAYS'] = int(os.environ.get('MAX_FILE_AGE_DAYS', 10))
app.config['MAX_CONTENT_LENGTH'] = int(os.environ.get('MAX_CONTENT_LENGTH', 2 * 1024 * 1024 * 1024))

logging.basicConfig(level=logging.INFO)


# ================== 工具函数 ==================
def sanitize_filename(filename):
    filename = os.path.basename(filename)
    safe_chars = r'[^\\/:*?"<>|\r\n]+'
    cleaned = ''.join(re.findall(safe_chars, filename)).strip(' .')
    return cleaned if cleaned else "unnamed_file"


def get_shared_text():
    if os.path.exists(TEXT_STORAGE):
        with open(TEXT_STORAGE, 'r', encoding='utf-8') as f:
            return json.load(f).get('content', '')
    return ""


def save_shared_text(text):
    with open(TEXT_STORAGE, 'w', encoding='utf-8') as f:
        json.dump({'content': text}, f, ensure_ascii=False)


def load_json_storage(filepath, default):
    if os.path.exists(filepath):
        try:
            with open(filepath, 'r', encoding='utf-8') as f:
                return json.load(f)
        except Exception:
            return default
    return default


def save_json_storage(filepath, data):
    with open(filepath, 'w', encoding='utf-8') as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def get_file_metadata():
    return load_json_storage(FILE_METADATA_STORAGE, {})


def save_file_metadata(metadata):
    save_json_storage(FILE_METADATA_STORAGE, metadata)


def unique_filename(filename):
    """若目标文件名已存在，自动追加 (1)/(2)... 返回可用的文件名"""
    target_dir = app.config['UPLOAD_FOLDER']
    base, ext = os.path.splitext(filename)
    candidate = filename
    n = 1
    while os.path.exists(os.path.join(target_dir, candidate)):
        candidate = f"{base} ({n}){ext}"
        n += 1
    return candidate


def cleanup_old_files():
    """删除超过 MAX_FILE_AGE_DAYS 天的文件"""
    metadata = get_file_metadata()
    current_time = time.time()
    max_age_seconds = app.config['MAX_FILE_AGE_DAYS'] * 24 * 3600
    deleted_count = 0

    for filename, upload_time in list(metadata.items()):
        filepath = os.path.join(app.config['UPLOAD_FOLDER'], filename)
        if current_time - upload_time > max_age_seconds:
            if os.path.exists(filepath):
                try:
                    os.remove(filepath)
                    logging.info(f"自动删除过期文件: {filename}")
                    deleted_count += 1
                except Exception as e:
                    logging.error(f"删除文件失败 {filename}: {e}")
            del metadata[filename]

    if deleted_count > 0:
        save_file_metadata(metadata)

    return deleted_count


# ================== 路由 ==================
@app.route('/')
def home():
    """功能选择首页"""
    cleanup_old_files()
    return render_template('home.html')


@app.route('/healthz')
def healthz():
    """健康检查"""
    return jsonify({
        'status': 'ok',
        'upload_folder': app.config['UPLOAD_FOLDER'],
        'max_file_age_days': app.config['MAX_FILE_AGE_DAYS'],
        'max_content_length': app.config['MAX_CONTENT_LENGTH'],
        'library_files': len(os.listdir(app.config['UPLOAD_FOLDER']))
        if os.path.isdir(app.config['UPLOAD_FOLDER']) else 0,
    })


@app.route('/upload-page')
def upload_page():
    """文件上传页面"""
    metadata = get_file_metadata()
    files = []

    for name in os.listdir(app.config['UPLOAD_FOLDER']):
        path = os.path.join(app.config['UPLOAD_FOLDER'], name)
        if os.path.isfile(path):
            upload_time = metadata.get(name, os.path.getctime(path))
            files.append({
                'name': name,
                'size': os.path.getsize(path),
                'upload_time': upload_time,
                'upload_date': datetime.fromtimestamp(upload_time).strftime('%Y-%m-%d %H:%M'),
                'url': url_for('download_file', filename=name)
            })

    files.sort(key=lambda x: x['upload_time'], reverse=True)
    return render_template('upload.html', files=files, shared_text=get_shared_text())


@app.route('/websites')
def websites_page():
    """常用网站管理页面"""
    websites = load_json_storage(WEBSITES_STORAGE, [])
    return render_template('websites.html', websites=websites)


@app.route('/url-joiner')
def url_joiner_page():
    """链接拼接工具页面"""
    prefixes = load_json_storage(PREFIXES_STORAGE, [])
    return render_template('url_joiner.html', prefixes=prefixes)


# ================== API - 文字共享 ==================
@app.route('/api/text', methods=['POST'])
def update_text():
    data = request.json
    save_shared_text(data.get('content', ''))
    return jsonify({'success': True})


# ================== API - 文件上传 ==================
@app.route('/upload', methods=['POST'])
def upload_file():
    if 'file' not in request.files:
        return jsonify({'error': '未选择文件'}), 400

    file = request.files['file']
    if not file.filename:
        return jsonify({'error': '文件名为空'}), 400

    safe_name = sanitize_filename(file.filename)
    filepath = os.path.join(app.config['UPLOAD_FOLDER'], safe_name)

    if os.path.exists(filepath):
        return jsonify({'error': '文件已存在'}), 409

    file.save(filepath)

    metadata = get_file_metadata()
    metadata[safe_name] = time.time()
    save_file_metadata(metadata)

    return jsonify({'success': True, 'filename': safe_name})


@app.route('/download/<path:filename>')
def download_file(filename):
    return send_from_directory(app.config['UPLOAD_FOLDER'], filename, as_attachment=True)


@app.route('/delete/<path:filename>', methods=['POST'])
def delete_file(filename):
    safe_name = sanitize_filename(filename)
    filepath = os.path.join(app.config['UPLOAD_FOLDER'], safe_name)

    if os.path.exists(filepath):
        os.remove(filepath)

        metadata = get_file_metadata()
        if safe_name in metadata:
            del metadata[safe_name]
            save_file_metadata(metadata)

        return jsonify({'success': True})
    return jsonify({'error': '文件不存在'}), 404


@app.route('/rename', methods=['POST'])
def rename_file():
    data = request.json
    old_name = sanitize_filename(data.get('old_name'))
    new_name = sanitize_filename(data.get('new_name'))

    old_path = os.path.join(app.config['UPLOAD_FOLDER'], old_name)
    new_path = os.path.join(app.config['UPLOAD_FOLDER'], new_name)

    if os.path.exists(new_path):
        return jsonify({'error': '新文件名已存在'}), 409

    if os.path.exists(old_path):
        os.rename(old_path, new_path)

        metadata = get_file_metadata()
        if old_name in metadata:
            metadata[new_name] = metadata.pop(old_name)
            save_file_metadata(metadata)

        return jsonify({'success': True})

    return jsonify({'error': '原文件不存在'}), 404


# ================== API - 网站管理 ==================
@app.route('/api/websites', methods=['GET'])
def get_websites():
    return jsonify(load_json_storage(WEBSITES_STORAGE, []))


@app.route('/api/websites', methods=['POST'])
def add_website():
    data = request.json
    websites = load_json_storage(WEBSITES_STORAGE, [])

    new_site = {
        'id': int(time.time() * 1000),
        'name': data.get('name', ''),
        'url': data.get('url', ''),
        'icon': data.get('icon', 'fa-globe')
    }

    websites.append(new_site)
    save_json_storage(WEBSITES_STORAGE, websites)

    return jsonify({'success': True, 'website': new_site})


@app.route('/api/websites/<int:website_id>', methods=['DELETE'])
def delete_website(website_id):
    websites = load_json_storage(WEBSITES_STORAGE, [])
    websites = [w for w in websites if w['id'] != website_id]
    save_json_storage(WEBSITES_STORAGE, websites)
    return jsonify({'success': True})


# ================== API - URL前缀管理 ==================
@app.route('/api/prefixes', methods=['GET'])
def get_prefixes():
    return jsonify(load_json_storage(PREFIXES_STORAGE, []))


@app.route('/api/prefixes', methods=['POST'])
def add_prefix():
    data = request.json
    prefixes = load_json_storage(PREFIXES_STORAGE, [])

    new_prefix = {
        'id': int(time.time() * 1000),
        'name': data.get('name', ''),
        'prefix': data.get('prefix', '')
    }

    prefixes.append(new_prefix)
    save_json_storage(PREFIXES_STORAGE, prefixes)

    return jsonify({'success': True, 'prefix': new_prefix})


@app.route('/api/prefixes/<int:prefix_id>', methods=['DELETE'])
def delete_prefix(prefix_id):
    prefixes = load_json_storage(PREFIXES_STORAGE, [])
    prefixes = [p for p in prefixes if p['id'] != prefix_id]
    save_json_storage(PREFIXES_STORAGE, prefixes)
    return jsonify({'success': True})


# ================== API - 文件清理 ==================
@app.route('/api/cleanup', methods=['POST'])
def manual_cleanup():
    deleted_count = cleanup_old_files()
    return jsonify({'success': True, 'deleted_count': deleted_count})


if __name__ == '__main__':
    app.run(host='0.0.0.0', port=int(os.environ.get('PORT', 9000)))
