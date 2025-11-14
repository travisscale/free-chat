import os
import json
import hashlib
from datetime import datetime
from flask import Flask, render_template, request, send_from_directory, jsonify
from flask_socketio import SocketIO, emit
from werkzeug.utils import secure_filename

app = Flask(__name__)
app.config['SECRET_KEY'] = 'free-chat-secret-key-is-very-important'
app.config['UPLOAD_FOLDER'] = 'uploads'
app.config['MAX_CONTENT_LENGTH'] = 50 * 1024 * 1024  # Flask's built-in size limit

# --- 全局变量和配置 (与之前版本相同) ---
HISTORY_FILE = 'chat_history.json'
IP_NICKNAMES_FILE = 'ip_nicknames.json'
MAX_INDIVIDUAL_SIZE = 50 * 1024 * 1024
# (其他存储管理变量保持不变)
STORAGE_WARNING_SIZE = 400 * 1024 * 1024
STORAGE_TRIGGER_SIZE = 450 * 1024 * 1024
STORAGE_CLEANUP_AMOUNT = 40 * 1024 * 1024

active_users = set()
user_sessions = {}

if not os.path.exists(app.config['UPLOAD_FOLDER']):
    os.makedirs(app.config['UPLOAD_FOLDER'])

socketio = SocketIO(app)

# (辅助函数 load_json_file, save_json_file, get_color_for_user 等保持不变)
# ...
def load_json_file(filepath, default_value):
    if not os.path.exists(filepath): return default_value
    try:
        with open(filepath, 'r', encoding='utf-8') as f: return json.load(f)
    except (json.JSONDecodeError, IOError): return default_value

def save_json_file(filepath, data):
    with open(filepath, 'w', encoding='utf-8') as f:
        json.dump(data, f, ensure_ascii=False, indent=2)

def get_color_for_user(username):
    colors = ['#e57373', '#f06292', '#ba68c8', '#9575cd', '#7986cb', '#64b5f6', '#4fc3f7', '#4dd0e1', '#4db6ac', '#81c784', '#aed581', '#ff8a65', '#d4e157', '#ffd54f', '#ffb74d']
    hash_object = hashlib.sha256(username.encode())
    hash_int = int(hash_object.hexdigest(), 16)
    return colors[hash_int % len(colors)]
# ...

chat_history = load_json_file(HISTORY_FILE, [])
ip_map = load_json_file(IP_NICKNAMES_FILE, {})
for data in ip_map.values():
    active_users.add(data['active_nickname'])
    
# (manage_disk_space 路由保持不变)
# ...
def get_folder_size(folder):
    total_size = 0
    for dirpath, _, filenames in os.walk(folder):
        for f in filenames:
            fp = os.path.join(dirpath, f)
            if not os.path.islink(fp):
                total_size += os.path.getsize(fp)
    return total_size

def manage_disk_space():
    global chat_history
    folder_size = get_folder_size(app.config['UPLOAD_FOLDER'])
    if folder_size > STORAGE_WARNING_SIZE:
        socketio.emit('storage_warning', {'current': folder_size, 'max': STORAGE_TRIGGER_SIZE})
    if folder_size > STORAGE_TRIGGER_SIZE:
        files_to_delete, freed_space = [], 0
        file_messages = sorted([msg for msg in chat_history if msg.get('type') == 'file'], key=lambda x: x.get('timestamp', ''))
        for file_msg in file_messages:
            if freed_space >= STORAGE_CLEANUP_AMOUNT: break
            unique_filename = os.path.basename(file_msg['url'])
            filepath = os.path.join(app.config['UPLOAD_FOLDER'], unique_filename)
            if os.path.exists(filepath):
                try:
                    file_size = os.path.getsize(filepath)
                    os.remove(filepath)
                    freed_space += file_size
                    files_to_delete.append(unique_filename)
                except OSError as e: print(f"Error deleting file {filepath}: {e}")
        if files_to_delete:
            chat_history = [msg for msg in chat_history if not (msg.get('type') == 'file' and os.path.basename(msg.get('url', '')) in files_to_delete)]
            save_json_file(HISTORY_FILE, chat_history)
            socketio.emit('system_message', {'msg': '存储空间已满，部分最旧的文件已被自动清理。'})
            socketio.emit('history_updated', {'history': chat_history})
# ...

# --- 路由 (新增 /http_upload) ---
@app.route('/')
def index():
    return render_template('index.html')

@app.route('/uploads/<filename>')
def uploaded_file(filename):
    return send_from_directory(app.config['UPLOAD_FOLDER'], filename)

@app.route('/http_upload', methods=['POST'])
def http_upload():
    """新的HTTP端点，专门用于接收文件上传"""
    if 'file' not in request.files:
        return jsonify({'error': 'No file part'}), 400
    
    file = request.files['file']
    user = request.form.get('user', '匿名')
    upload_id = request.form.get('upload_id', '') # 获取前端生成的唯一ID

    if file.filename == '':
        return jsonify({'error': 'No selected file'}), 400

    # 检查并管理磁盘空间
    manage_disk_space()

    if file:
        safe_filename = secure_filename(file.filename)
        filename_to_save = f"{user}_{__import__('time').time()}_{safe_filename}"
        filepath = os.path.join(app.config['UPLOAD_FOLDER'], filename_to_save)
        file.save(filepath)

        # 文件保存成功后，准备消息数据
        file_data = {
            'user': user,
            'filename': file.filename,
            'url': f'/uploads/{filename_to_save}'
        }
        # 将消息存入历史记录并获取完整消息对象
        final_message = process_and_store_message(file_data, 'file')
        
        # 广播上传完成事件，并附上最终的消息对象和唯一ID
        socketio.emit('upload_complete', {'message': final_message, 'upload_id': upload_id})
        
        return jsonify({'success': True}), 200
    
    return jsonify({'error': 'File upload failed'}), 500


# --- SocketIO 事件处理 (重大修改) ---
# (disconnect 和 user_join 保持不变)
# ...
@socketio.on('disconnect')
def handle_disconnect():
    sid = request.sid
    if sid in user_sessions:
        username = user_sessions.pop(sid)
        emit('system_message', {'msg': f'"{username}" 离开了聊天室。'}, broadcast=True)

@socketio.on('user_join')
def handle_user_join(new_username):
    global chat_history, ip_map, active_users
    sid, ip_address = request.sid, request.remote_addr
    for ip, data in ip_map.items():
        if ip != ip_address and data['active_nickname'] == new_username:
            emit('username_taken'); return
    ip_data = ip_map.get(ip_address, {'active_nickname': new_username, 'all_nicknames': [new_username]})
    old_active_nickname = ip_data['active_nickname']
    if old_active_nickname != new_username:
        if old_active_nickname in active_users: active_users.remove(old_active_nickname)
        ip_data['active_nickname'] = new_username
        if new_username not in ip_data['all_nicknames']: ip_data['all_nicknames'].append(new_username)
    active_users.add(new_username)
    ip_map[ip_address] = ip_data
    user_sessions[sid] = new_username
    history_changed = False
    for msg in chat_history:
        if msg.get('user') in ip_data['all_nicknames']:
            should_be_struck = (msg['user'] != new_username)
            if msg.get('strikethrough', False) != should_be_struck:
                msg['strikethrough'] = should_be_struck
                history_changed = True
    save_json_file(IP_NICKNAMES_FILE, ip_map)
    if history_changed:
        save_json_file(HISTORY_FILE, chat_history)
        emit('history_updated', {'history': chat_history}, broadcast=True)
    print(f'用户 {new_username} (IP: {ip_address}) 加入了聊天室')
    emit('join_success', {'username': new_username, 'history': chat_history})
    emit('system_message', {'msg': f'欢迎 "{new_username}" 加入聊天室！'}, broadcast=True, include_self=False)
# ...

def process_and_store_message(data, msg_type):
    """此函数现在会返回创建的消息对象"""
    global chat_history
    data['color'] = get_color_for_user(data['user'])
    data['timestamp'] = datetime.now().isoformat()
    
    message_to_store = data.copy()
    message_to_store['type'] = msg_type
    message_to_store['strikethrough'] = False
    
    chat_history.append(message_to_store)
    save_json_file(HISTORY_FILE, chat_history)
    
    return message_to_store # 返回完整的消息对象

@socketio.on('new_message')
def handle_new_message(data):
    final_message = process_and_store_message(data, 'chat')
    emit('chat_message', final_message, broadcast=True)

# --- 新的SocketIO事件，用于处理进度条 ---
@socketio.on('upload_start')
def handle_upload_start(data):
    """当中继“开始上传”通知时触发"""
    emit('show_progress_bar', data, broadcast=True)

@socketio.on('upload_progress')
def handle_upload_progress(data):
    """当中继进度更新时触发"""
    emit('update_progress', data, broadcast=True)


if __name__ == '__main__':
    socketio.run(app, debug=True, host='0.0.0.0', port=5003)






