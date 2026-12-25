from flask import Flask, request, redirect, session, render_template_string, url_for, jsonify
from flask_socketio import SocketIO, emit, join_room
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.utils import secure_filename
from datetime import timedelta
import sqlite3, os, uuid

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "change-this-secret-key")
app.permanent_session_lifetime = timedelta(days=365)
app.config["MAX_CONTENT_LENGTH"] = 3 * 1024 * 1024

socketio = SocketIO(app, cors_allowed_origins="*", async_mode="threading")
DB = "zchat.db"
UPLOAD_FOLDER = "static/uploads"
os.makedirs(UPLOAD_FOLDER, exist_ok=True)
active_sessions = {}
ALLOWED_EXTENSIONS = {"png", "jpg", "jpeg", "gif", "webp"}
FAVICON = '<link rel="icon" type="image/jpeg" href="/static/logo.jpg">'


def get_db():
    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row
    return con


def init_db():
    con = get_db()
    con.execute("""CREATE TABLE IF NOT EXISTS users(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        username TEXT UNIQUE NOT NULL,
        password TEXT NOT NULL,
        display_name TEXT,
        bio TEXT,
        photo TEXT
    )""")
    con.execute("""CREATE TABLE IF NOT EXISTS messages(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        sender TEXT NOT NULL,
        receiver TEXT NOT NULL,
        message TEXT NOT NULL,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )""")
    # Preferences are private to each account. One user's action never changes the other user's list.
    con.execute("""CREATE TABLE IF NOT EXISTS chat_preferences(
        owner TEXT NOT NULL,
        other_user TEXT NOT NULL,
        blocked INTEGER NOT NULL DEFAULT 0,
        archived INTEGER NOT NULL DEFAULT 0,
        hidden INTEGER NOT NULL DEFAULT 0,
        clear_before_id INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY(owner, other_user)
    )""")
    cols = {r["name"] for r in con.execute("PRAGMA table_info(users)")}
    for name, definition in [("display_name", "TEXT"), ("bio", "TEXT"), ("photo", "TEXT")]:
        if name not in cols:
            con.execute(f"ALTER TABLE users ADD COLUMN {name} {definition}")
    con.execute("UPDATE users SET display_name=username WHERE display_name IS NULL OR display_name=''")
    con.commit()
    con.close()


init_db()


def get_user(username):
    if not username:
        return None
    con = get_db()
    user = con.execute("SELECT * FROM users WHERE username=?", (username,)).fetchone()
    con.close()
    return user


def photo_url(user):
    if user and user["photo"]:
        return url_for("static", filename="uploads/" + user["photo"])
    return url_for("static", filename="logo.jpg")


def pref(con, owner, other):
    con.execute("INSERT OR IGNORE INTO chat_preferences(owner,other_user) VALUES(?,?)", (owner, other))
    return con.execute("SELECT * FROM chat_preferences WHERE owner=? AND other_user=?", (owner, other)).fetchone()


def blocked_either_way(con, a, b):
    row = con.execute("""SELECT 1 FROM chat_preferences
        WHERE blocked=1 AND ((owner=? AND other_user=?) OR (owner=? AND other_user=?)) LIMIT 1""",
        (a, b, b, a)).fetchone()
    return bool(row)


LOGIN = """
<!doctype html><html><head><title>Z Chat - Login</title>""" + FAVICON + """
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
*{box-sizing:border-box}body{margin:0;min-height:100vh;display:grid;place-items:center;background:linear-gradient(135deg,#09051b,#17103c);font-family:Arial;color:white;padding:20px}
.card{width:100%;max-width:400px;padding:32px 26px;background:#ffffff10;border:1px solid #ffffff20;border-radius:22px;text-align:center}
.logo{width:105px;height:105px;object-fit:contain;border-radius:18px}h1{color:#a78bfa}p{color:#bbb}
input{width:100%;padding:14px;margin:9px 0;border:1px solid #555;border-radius:10px;background:#ffffff12;color:white;font-size:16px}
button{padding:12px 16px;border:0;border-radius:10px;background:linear-gradient(90deg,#8b5cf6,#06b6d4);color:white;font-weight:bold;cursor:pointer}
.primary{width:100%;margin-top:12px;font-size:16px}a{color:#67e8f9;text-decoration:none}.error{color:#fb7185}
</style></head><body><div class="card"><img src="/static/logo.jpg" class="logo"><h1>Z CHAT</h1><p>Welcome back! Login to continue.</p>
{% if error %}<p class="error">{{error}}</p>{% endif %}
<form method="POST"><input name="username" placeholder="Username" required><input name="password" type="password" placeholder="Password" required><button class="primary">LOGIN</button></form>
<p>Don't have an account? <a href="/register">Create Account</a></p></div></body></html>
"""

REGISTER = """
<!doctype html><html><head><title>Z Chat - Register</title>""" + FAVICON + """
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
*{box-sizing:border-box}body{margin:0;min-height:100vh;display:grid;place-items:center;background:linear-gradient(135deg,#09051b,#17103c);font-family:Arial;color:white;padding:20px}
.card{width:100%;max-width:400px;padding:32px 26px;background:#ffffff10;border:1px solid #ffffff20;border-radius:22px;text-align:center}
.logo{width:105px;height:105px;object-fit:contain;border-radius:18px}h1{color:#a78bfa}p{color:#bbb}
input{width:100%;padding:14px;margin:9px 0;border:1px solid #555;border-radius:10px;background:#ffffff12;color:white;font-size:16px}
button{width:100%;padding:14px;margin-top:12px;border:0;border-radius:10px;background:linear-gradient(90deg,#8b5cf6,#06b6d4);color:white;font-weight:bold;cursor:pointer}
a{color:#67e8f9;text-decoration:none}.error{color:#fb7185}
</style></head><body><div class="card"><img src="/static/logo.jpg" class="logo"><h1>CREATE ACCOUNT</h1><p>Join Z Chat today</p>
{% if error %}<p class="error">{{error}}</p>{% endif %}
<form method="POST"><input name="username" placeholder="Choose Username" required><input name="password" type="password" placeholder="Choose Password" required><button>REGISTER</button></form>
<p>Already have an account? <a href="/login">Login</a></p></div></body></html>
"""

PROFILE = """
<!doctype html><html><head><title>My Profile - Z Chat</title>""" + FAVICON + """
<meta name="viewport" content="width=device-width,initial-scale=1"><style>
*{box-sizing:border-box}body{margin:0;min-height:100vh;padding:20px;background:linear-gradient(135deg,#09051b,#17103c);color:white;font-family:Arial}
.card{max-width:480px;margin:35px auto;padding:28px;background:#ffffff10;border:1px solid #ffffff25;border-radius:22px;text-align:center}
.logo{width:55px;height:55px;object-fit:contain}.avatar{width:125px;height:125px;border-radius:50%;object-fit:cover;border:3px solid #9b7bff;margin:15px}
input,textarea{width:100%;padding:13px;margin:9px 0;border:1px solid #555;border-radius:10px;background:#ffffff12;color:white;font-size:15px}
textarea{height:100px}button{width:100%;padding:14px;margin-top:12px;border:0;border-radius:10px;background:linear-gradient(90deg,#8b5cf6,#06b6d4);color:white;font-weight:bold}
a{color:#67e8f9;text-decoration:none}.small{color:#aaa;font-size:13px}.error{color:#fb7185}.success{color:#4ade80}
</style></head><body><div class="card"><img src="/static/logo.jpg" class="logo"><h2>MY PROFILE</h2><img src="{{photo}}" class="avatar"><p>@{{user.username}}</p>
{% if error %}<p class="error">{{error}}</p>{% endif %}{% if success %}<p class="success">{{success}}</p>{% endif %}
<form method="POST" enctype="multipart/form-data"><label>Display Name</label><input name="display_name" value="{{user.display_name or user.username}}" maxlength="40" required>
<label>Profile Picture</label><input type="file" name="photo" accept="image/png,image/jpeg,image/gif,image/webp"><p class="small">Maximum 3 MB.</p>
<label>Bio</label><textarea name="bio" maxlength="250">{{user.bio or ''}}</textarea><button>SAVE PROFILE</button></form>
<p><a href="/chat">← Back to Chat</a></p></div></body></html>
"""

CHAT = """
<!doctype html><html><head><title>Z Chat</title>""" + FAVICON + """
<meta name="viewport" content="width=device-width,initial-scale=1"><script src="https://cdn.socket.io/4.8.1/socket.io.min.js"></script>
<style>
*{box-sizing:border-box}body{margin:0;background:#0b0820;color:white;font-family:Arial;height:100vh;overflow:hidden}
.header{height:66px;background:#171131;border-bottom:1px solid #ffffff20;display:flex;align-items:center;padding:0 18px;justify-content:space-between}
.brand{display:flex;align-items:center;gap:10px;font-size:21px;font-weight:bold}.brand img{width:42px;height:42px;object-fit:contain;border-radius:9px}
.header a{color:#67e8f9;text-decoration:none;margin-left:12px}.layout{display:grid;grid-template-columns:270px 1fr 210px;height:calc(100vh - 66px)}
.sidebar,.profile{background:#120e2b;padding:14px;overflow:auto}.sidebar{border-right:1px solid #ffffff15}.profile{border-left:1px solid #ffffff15;text-align:center}
.user{padding:10px;margin:7px 0;background:#ffffff0d;border-radius:10px;cursor:pointer;display:flex;align-items:center;gap:9px}
.user:hover,.user.active{background:#51369a}.user img{width:38px;height:38px;border-radius:50%;object-fit:cover}.status{color:#4ade80;font-size:11px}
.chat{display:flex;flex-direction:column;min-width:0}.chat-title{padding:13px;background:#171131;border-bottom:1px solid #ffffff15;display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap}
.actions{display:flex;gap:5px;flex-wrap:wrap}.actions button,.tabs button{font-size:11px;padding:8px 9px}.danger{background:#9f3455!important}.muted{background:#51466f!important}
.messages{flex:1;padding:18px;overflow-y:auto;display:flex;flex-direction:column;gap:10px}.msg{max-width:75%;padding:11px 14px;border-radius:14px;background:#292044;overflow-wrap:anywhere}.mine{align-self:flex-end;background:#6941c6}.theirs{align-self:flex-start}
.send{display:flex;padding:12px;background:#171131;gap:8px}.send input{flex:1;min-width:0;padding:13px;border:1px solid #555;border-radius:10px;background:#ffffff10;color:white;font-size:15px}
button{border:0;border-radius:9px;background:linear-gradient(90deg,#8b5cf6,#06b6d4);color:white;font-weight:bold;cursor:pointer}
.my-avatar{width:90px;height:90px;border-radius:50%;object-fit:cover}.small{font-size:12px;color:#aaa}.tabs{display:flex;gap:5px;margin:10px 0}.tabs button{flex:1}
.notice{padding:12px;color:#fbbf24;text-align:center}
@media(max-width:850px){.layout{grid-template-columns:115px 1fr;height:calc(100vh - 66px)}.profile{display:none}.sidebar{padding:6px}.user{font-size:11px;padding:7px;display:block;text-align:center}.user img{width:36px;height:36px}.header{padding:0 8px}.header a{margin-left:6px;font-size:11px}.brand{font-size:16px}.brand img{width:35px;height:35px}.chat-title{padding:9px}.actions button{font-size:9px;padding:7px 6px}}
</style></head><body>
<div class="header"><div class="brand"><img src="/static/logo.jpg"> Z CHAT</div><div><span>{{me.display_name or me.username}}</span><a href="/profile">Profile</a><a href="/logout">Logout</a></div></div>
<div class="layout"><aside class="sidebar"><h3>Chats</h3><div class="tabs"><button onclick="showTab('active')">Chats</button><button onclick="showTab('archive')">Archive</button></div><div id="users">
{% for u in users %}<div class="user" data-username="{{u.username}}" data-display="{{u.display_name or u.username}}" data-photo="{{u.photo_url}}">
<img src="{{u.photo_url}}"><div><div>{{u.display_name or u.username}}</div><div class="status" id="status-{{u.username}}">Offline</div></div></div>{% endfor %}
</div></aside>
<main class="chat"><div class="chat-title"><strong id="chatTitle">Select a user to chat</strong>
<div class="actions" id="chatActions" hidden>
<button onclick="chatAction('clear')">Delete Chat</button><button onclick="chatAction('hide')" class="muted">Delete User</button>
<button onclick="chatAction('block')" class="danger" id="blockBtn">Block</button><button onclick="chatAction('archive')" class="muted" id="archiveBtn">Archive</button>
</div></div><div class="messages" id="messages"><div class="notice">Select a user to start chatting.</div></div>
<form class="send" onsubmit="sendMessage(event)"><input id="messageInput" placeholder="Write a message..." autocomplete="off"><button>Send</button></form></main>
<aside class="profile"><img src="{{my_photo}}" class="my-avatar"><h3>{{me.display_name or me.username}}</h3><p class="small">@{{me.username}}</p><p>{{me.bio or 'No bio yet.'}}</p><p class="status">● Account Active</p><a href="/profile">Edit Profile</a></aside></div>
<script>
const socket=io();const me={{me.username|tojson}};let currentUser=null;let activeTab='active';let currentState={blocked:false,archived:false};
socket.on('connect',()=>socket.emit('join_chat',{username:me}));
socket.on('connect_error',e=>console.error(e));
document.querySelectorAll('.user').forEach(el=>el.addEventListener('click',()=>openChat(el.dataset.username,el)));
function showTab(tab){activeTab=tab;document.querySelectorAll('.user').forEach(el=>el.style.display='none');fetch('/api/chats').then(r=>r.json()).then(data=>{const list=tab==='archive'?data.archived:data.active;const root=document.getElementById('users');root.innerHTML='';list.forEach(u=>{const el=document.createElement('div');el.className='user';el.dataset.username=u.username;el.dataset.display=u.display_name;el.innerHTML='<img src="'+u.photo_url+'"><div><div></div><div class="status"></div></div>';el.querySelector('div div').textContent=u.display_name;el.querySelector('.status').textContent=u.online?'Online':'Offline';el.addEventListener('click',()=>openChat(u.username,el));root.appendChild(el);});});}
function openChat(username,el){currentUser=username;document.getElementById('chatTitle').textContent=el.dataset.display||username;document.querySelectorAll('.user').forEach(x=>x.classList.remove('active'));el.classList.add('active');document.getElementById('chatActions').hidden=false;document.getElementById('messages').innerHTML='';fetch('/api/state/'+encodeURIComponent(username)).then(r=>r.json()).then(s=>{currentState=s;document.getElementById('blockBtn').textContent=s.blocked?'Unblock':'Block';document.getElementById('archiveBtn').textContent=s.archived?'Restore':'Archive';document.getElementById('messageInput').disabled=s.blocked;document.querySelector('.send button').disabled=s.blocked;});socket.emit('load_messages',{other:username});}
function chatAction(action){if(!currentUser)return;let promptText={clear:'Delete your chat history with this user for your account?',hide:'Remove this user from your chat list?',block:currentState.blocked?'Unblock this user?':'Block this user?',archive:currentState.archived?'Restore this chat?':'Move this chat to Archive?'}[action];if(!confirm(promptText))return;fetch('/api/action',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({other:currentUser,action})}).then(r=>r.json()).then(d=>{if(!d.ok){alert(d.error||'Action failed');return;}if(action==='clear')document.getElementById('messages').innerHTML='';if(action==='hide'){currentUser=null;document.getElementById('chatTitle').textContent='Select a user to chat';document.getElementById('chatActions').hidden=true;document.getElementById('messages').innerHTML='';}if(action==='block'||action==='archive'){currentState=d.state;document.getElementById('blockBtn').textContent=d.state.blocked?'Unblock':'Block';document.getElementById('archiveBtn').textContent=d.state.archived?'Restore':'Archive';document.getElementById('messageInput').disabled=d.state.blocked;document.querySelector('.send button').disabled=d.state.blocked;}showTab(activeTab);});}
socket.on('chat_history',data=>{const box=document.getElementById('messages');box.innerHTML='';data.forEach(showMessage);box.scrollTop=box.scrollHeight;});
function showMessage(m){const box=document.getElementById('messages');const div=document.createElement('div');div.className='msg '+(m.sender===me?'mine':'theirs');div.textContent=m.sender+': '+m.message;box.appendChild(div);box.scrollTop=box.scrollHeight;}
function sendMessage(e){e.preventDefault();const input=document.getElementById('messageInput');const message=input.value.trim();if(!message||!currentUser)return;if(currentState.blocked){alert('This user is blocked.');return;}if(!socket.connected){alert('Chat server is not connected. Please refresh.');return;}socket.emit('send_message',{receiver:currentUser,message});input.value='';}
socket.on('new_message',m=>{if(currentUser===m.sender||currentUser===m.receiver)showMessage(m);});
socket.on('user_status',d=>{document.querySelectorAll('.user').forEach(el=>{if(el.dataset.username===d.username){const s=el.querySelector('.status');if(s)s.textContent=d.online?'Online':'Offline';}});});
showTab('active');
</script></body></html>
"""


@app.route("/")
def home():
    return redirect("/chat" if session.get("username") else "/login")


@app.route("/register", methods=["GET", "POST"])
def register():
    error = None
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        if len(username) < 3 or len(username) > 30 or len(password) < 4:
            error = "Username must be 3-30 characters and password at least 4 characters."
        else:
            con = get_db()
            try:
                con.execute("INSERT INTO users(username,password,display_name) VALUES(?,?,?)",
                            (username, generate_password_hash(password), username))
                con.commit()
                return redirect("/login")
            except sqlite3.IntegrityError:
                error = "Username already exists."
            finally:
                con.close()
    return render_template_string(REGISTER, error=error)


@app.route("/login", methods=["GET", "POST"])
def login():
    error = None
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        con = get_db()
        user = con.execute("SELECT * FROM users WHERE username=?", (username,)).fetchone()
        con.close()
        if user and check_password_hash(user["password"], password):
            session.permanent = True
            session["username"] = username
            return redirect("/chat")
        error = "Wrong username or password."
    return render_template_string(LOGIN, error=error)


@app.route("/profile", methods=["GET", "POST"])
def profile():
    username = session.get("username")
    user = get_user(username)
    if not user:
        session.clear()
        return redirect("/login")
    error = success = None
    if request.method == "POST":
        name = request.form.get("display_name", "").strip()
        bio = request.form.get("bio", "").strip()
        photo = request.files.get("photo")
        new_photo = None
        if not name or len(name) > 40:
            error = "Name must be between 1 and 40 characters."
        elif len(bio) > 250:
            error = "Bio must be 250 characters or less."
        elif photo and photo.filename:
            if "." not in photo.filename or photo.filename.rsplit(".", 1)[1].lower() not in ALLOWED_EXTENSIONS:
                error = "Please choose JPG, PNG, GIF or WEBP."
            else:
                ext = photo.filename.rsplit(".", 1)[1].lower()
                new_photo = secure_filename(str(uuid.uuid4()) + "." + ext)
                photo.save(os.path.join(UPLOAD_FOLDER, new_photo))
        if not error:
            con = get_db()
            if new_photo:
                con.execute("UPDATE users SET display_name=?,bio=?,photo=? WHERE username=?",
                            (name, bio, new_photo, username))
            else:
                con.execute("UPDATE users SET display_name=?,bio=? WHERE username=?", (name, bio, username))
            con.commit()
            con.close()
            success = "Profile updated successfully!"
            user = get_user(username)
    return render_template_string(PROFILE, user=user, photo=photo_url(user), error=error, success=success)


@app.route("/chat")
def chat():
    username = session.get("username")
    me = get_user(username)
    if not me:
        session.clear()
        return redirect("/login")
    con = get_db()
    rows = con.execute("SELECT * FROM users WHERE username<>? ORDER BY username", (username,)).fetchall()
    con.close()
    users = []
    for u in rows:
        item = dict(u)
        item["photo_url"] = photo_url(u)
        users.append(item)
    return render_template_string(CHAT, me=me, users=users, my_photo=photo_url(me))


@app.route("/api/chats")
def api_chats():
    owner = session.get("username")
    if not get_user(owner):
        return jsonify(error="Please log in."), 401
    con = get_db()
    rows = con.execute("""SELECT u.username,u.display_name,u.photo,p.archived,p.hidden
        FROM users u LEFT JOIN chat_preferences p
        ON p.owner=? AND p.other_user=u.username
        WHERE u.username<>? ORDER BY u.username""", (owner, owner)).fetchall()
    active, archived = [], []
    for row in rows:
        item = {"username": row["username"], "display_name": row["display_name"] or row["username"],
                "photo_url": url_for("static", filename="uploads/" + row["photo"]) if row["photo"] else url_for("static", filename="logo.jpg"),
                "online": row["username"] in active_sessions.values()}
        if row["hidden"]:
            continue
        (archived if row["archived"] else active).append(item)
    con.close()
    return jsonify(active=active, archived=archived)


@app.route("/api/state/<other>")
def api_state(other):
    owner = session.get("username")
    if not owner or not get_user(owner):
        return jsonify(error="Please log in."), 401
    con = get_db()
    if not get_user(other):
        con.close()
        return jsonify(error="User not found."), 404
    p = pref(con, owner, other)
    result = {"blocked": bool(p["blocked"]), "archived": bool(p["archived"])}
    con.commit()
    con.close()
    return jsonify(result)


@app.route("/api/action", methods=["POST"])
def api_action():
    owner = session.get("username")
    if not owner or not get_user(owner):
        return jsonify(ok=False, error="Please log in."), 401
    data = request.get_json(silent=True) or {}
    other, action = data.get("other"), data.get("action")
    if not isinstance(other, str) or other == owner or not get_user(other):
        return jsonify(ok=False, error="Invalid user."), 400
    con = get_db()
    p = pref(con, owner, other)
    if action == "clear":
        last = con.execute("""SELECT COALESCE(MAX(id),0) AS last_id FROM messages
            WHERE (sender=? AND receiver=?) OR (sender=? AND receiver=?)""",
            (owner, other, other, owner)).fetchone()["last_id"]
        con.execute("UPDATE chat_preferences SET clear_before_id=? WHERE owner=? AND other_user=?",
                    (last, owner, other))
    elif action == "hide":
        con.execute("UPDATE chat_preferences SET hidden=1 WHERE owner=? AND other_user=?", (owner, other))
    elif action == "block":
        con.execute("UPDATE chat_preferences SET blocked=? WHERE owner=? AND other_user=?",
                    (0 if p["blocked"] else 1, owner, other))
    elif action == "archive":
        con.execute("UPDATE chat_preferences SET archived=? WHERE owner=? AND other_user=?",
                    (0 if p["archived"] else 1, owner, other))
    else:
        con.close()
        return jsonify(ok=False, error="Unknown action."), 400
    updated = pref(con, owner, other)
    state = {"blocked": bool(updated["blocked"]), "archived": bool(updated["archived"])}
    con.commit()
    con.close()
    return jsonify(ok=True, state=state)


@app.route("/logout")
def logout():
    session.clear()
    return redirect("/login")


@socketio.on("join_chat")
def on_join(data):
    username = session.get("username")
    if not username or not isinstance(data, dict) or data.get("username") != username or not get_user(username):
        return
    active_sessions[request.sid] = username
    join_room(username)
    emit("user_status", {"username": username, "online": True}, broadcast=True)


@socketio.on("disconnect")
def on_disconnect():
    username = active_sessions.pop(request.sid, None)
    if username and username not in active_sessions.values():
        emit("user_status", {"username": username, "online": False}, broadcast=True)


@socketio.on("load_messages")
def load_messages(data):
    owner = session.get("username")
    if not owner or not isinstance(data, dict):
        return
    other = data.get("other")
    if not isinstance(other, str) or not get_user(other) or other == owner:
        return
    con = get_db()
    if blocked_either_way(con, owner, other):
        emit("chat_history", [])
        con.close()
        return
    p = pref(con, owner, other)
    cutoff = p["clear_before_id"]
    rows = con.execute("""SELECT id,sender,receiver,message,created_at FROM messages
        WHERE id>? AND ((sender=? AND receiver=?) OR (sender=? AND receiver=?)) ORDER BY id""",
        (cutoff, owner, other, other, owner)).fetchall()
    con.commit()
    con.close()
    emit("chat_history", [dict(r) for r in rows])


@socketio.on("send_message")
def send_message(data):
    sender = session.get("username")
    if not sender or not isinstance(data, dict):
        return
    receiver, message = data.get("receiver"), data.get("message", "")
    if not isinstance(receiver, str) or not isinstance(message, str):
        return
    message = message.strip()
    if not message or len(message) > 5000 or receiver == sender or not get_user(receiver):
        return
    con = get_db()
    if blocked_either_way(con, sender, receiver):
        con.close()
        emit("send_error", {"message": "This chat is blocked."})
        return
    con.execute("INSERT INTO messages(sender,receiver,message) VALUES(?,?,?)", (sender, receiver, message))
    con.commit()
    con.close()
    payload = {"sender": sender, "receiver": receiver, "message": message}
    emit("new_message", payload, to=sender)
    emit("new_message", payload, to=receiver)


if __name__ == "__main__":
    print("Z Chat server starting...")
    socketio.run(app, host="0.0.0.0", port=int(os.environ.get("PORT", 5000)), debug=False)
