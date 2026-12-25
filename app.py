
from flask import Flask, request, redirect, session, render_template_string, url_for
from flask_socketio import SocketIO, emit, join_room
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.utils import secure_filename
from datetime import timedelta
import sqlite3
import os
import uuid

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "temporary-local-key")
app.permanent_session_lifetime = timedelta(days=365)
app.config["MAX_CONTENT_LENGTH"] = 3 * 1024 * 1024

socketio = SocketIO(
    app,
    cors_allowed_origins="*",
    async_mode="threading"
)

DB = "zchat.db"
UPLOAD_FOLDER = "static/uploads"
os.makedirs(UPLOAD_FOLDER, exist_ok=True)

active_sessions = {}
ALLOWED_EXTENSIONS = {"png", "jpg", "jpeg", "gif", "webp"}

FAVICON = '<link rel="icon" type="image/jpeg" href="/static/logo.jpg">'


def get_db():
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    conn = get_db()

    conn.execute("""
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT UNIQUE NOT NULL,
            password TEXT NOT NULL
        )
    """)

    conn.execute("""
        CREATE TABLE IF NOT EXISTS messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            sender TEXT NOT NULL,
            receiver TEXT NOT NULL,
            message TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)

    columns = [
        row["name"]
        for row in conn.execute("PRAGMA table_info(users)").fetchall()
    ]

    if "display_name" not in columns:
        conn.execute("ALTER TABLE users ADD COLUMN display_name TEXT")

    if "bio" not in columns:
        conn.execute("ALTER TABLE users ADD COLUMN bio TEXT")

    if "photo" not in columns:
        conn.execute("ALTER TABLE users ADD COLUMN photo TEXT")

    conn.execute("""
        UPDATE users
        SET display_name=username
        WHERE display_name IS NULL OR display_name=''
    """)

    conn.commit()
    conn.close()


init_db()


def allowed_file(filename):
    return (
        "." in filename
        and filename.rsplit(".", 1)[1].lower() in ALLOWED_EXTENSIONS
    )


def get_user(username):
    if not username:
        return None

    conn = get_db()
    user = conn.execute(
        "SELECT * FROM users WHERE username=?",
        (username,)
    ).fetchone()
    conn.close()
    return user


def photo_url(user):
    if user and user["photo"]:
        return url_for("static", filename="uploads/" + user["photo"])

    return url_for("static", filename="logo.jpg")


LOGIN = """
<!DOCTYPE html>
<html>
<head>
<title>Z Chat - Login</title>
""" + FAVICON + """
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
*{box-sizing:border-box}
body{
 margin:0;min-height:100vh;display:flex;align-items:center;
 justify-content:center;background:linear-gradient(135deg,#09051b,#17103c);
 font-family:Arial;color:white;padding:20px
}
.card{
 width:100%;max-width:400px;padding:35px 28px;
 background:#ffffff10;border:1px solid #ffffff20;
 border-radius:22px;text-align:center
}
.brand-logo{width:110px;height:110px;object-fit:contain;border-radius:20px}
h1{color:#a78bfa}
p{color:#bbb}
input{
 width:100%;padding:14px;margin:9px 0;border:1px solid #555;
 border-radius:10px;background:#ffffff12;color:white;font-size:16px
}
button{
 width:100%;padding:14px;margin-top:12px;border:0;
 border-radius:10px;background:linear-gradient(90deg,#8b5cf6,#06b6d4);
 color:white;font-size:16px;font-weight:bold;cursor:pointer
}
a{color:#67e8f9;text-decoration:none}
.error{color:#fb7185}
</style>
</head>
<body>
<div class="card">
<img src="/static/logo.jpg" class="brand-logo">
<h1>Z CHAT</h1>
<p>Welcome back! Login to continue.</p>
{% if error %}<p class="error">{{error}}</p>{% endif %}
<form method="POST">
<input name="username" placeholder="Username" required>
<input name="password" type="password" placeholder="Password" required>
<button type="submit">LOGIN</button>
</form>
<p>Don't have an account? <a href="/register">Create Account</a></p>
</div>
</body>
</html>
"""


REGISTER = """
<!DOCTYPE html>
<html>
<head>
<title>Z Chat - Register</title>
""" + FAVICON + """
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
*{box-sizing:border-box}
body{
 margin:0;min-height:100vh;display:flex;align-items:center;
 justify-content:center;background:linear-gradient(135deg,#09051b,#17103c);
 font-family:Arial;color:white;padding:20px
}
.card{
 width:100%;max-width:400px;padding:35px 28px;
 background:#ffffff10;border:1px solid #ffffff20;
 border-radius:22px;text-align:center
}
.brand-logo{width:110px;height:110px;object-fit:contain;border-radius:20px}
h1{color:#a78bfa}
p{color:#bbb}
input{
 width:100%;padding:14px;margin:9px 0;border:1px solid #555;
 border-radius:10px;background:#ffffff12;color:white;font-size:16px
}
button{
 width:100%;padding:14px;margin-top:12px;border:0;
 border-radius:10px;background:linear-gradient(90deg,#8b5cf6,#06b6d4);
 color:white;font-size:16px;font-weight:bold;cursor:pointer
}
a{color:#67e8f9;text-decoration:none}
.error{color:#fb7185}
</style>
</head>
<body>
<div class="card">
<img src="/static/logo.jpg" class="brand-logo">
<h1>CREATE ACCOUNT</h1>
<p>Join Z Chat today</p>
{% if error %}<p class="error">{{error}}</p>{% endif %}
<form method="POST">
<input name="username" placeholder="Choose Username" required>
<input name="password" type="password" placeholder="Choose Password" required>
<button type="submit">REGISTER</button>
</form>
<p>Already have an account? <a href="/login">Login</a></p>
</div>
</body>
</html>
"""


PROFILE = """
<!DOCTYPE html>
<html>
<head>
<title>My Profile - Z Chat</title>
""" + FAVICON + """
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
*{box-sizing:border-box}
body{
 margin:0;min-height:100vh;padding:20px;
 background:linear-gradient(135deg,#09051b,#17103c);
 color:white;font-family:Arial
}
.card{
 max-width:480px;margin:35px auto;padding:28px;
 background:#ffffff10;border:1px solid #ffffff25;
 border-radius:22px;text-align:center
}
.logo{width:55px;height:55px;object-fit:contain}
.avatar{
 width:125px;height:125px;border-radius:50%;
 object-fit:cover;border:3px solid #9b7bff;margin:15px
}
input,textarea{
 width:100%;padding:13px;margin:9px 0;
 border:1px solid #555;border-radius:10px;
 background:#ffffff12;color:white;font-size:15px
}
textarea{height:100px;resize:vertical}
button{
 width:100%;padding:14px;margin-top:12px;border:0;
 border-radius:10px;background:linear-gradient(90deg,#8b5cf6,#06b6d4);
 color:white;font-size:16px;font-weight:bold;cursor:pointer
}
a{color:#67e8f9;text-decoration:none}
.small{color:#aaa;font-size:13px}
.error{color:#fb7185}
.success{color:#4ade80}
</style>
</head>
<body>
<div class="card">
<img src="/static/logo.jpg" class="logo">
<h2>MY PROFILE</h2>
<img src="{{photo}}" class="avatar">
<p>@{{user.username}}</p>
{% if error %}<p class="error">{{error}}</p>{% endif %}
{% if success %}<p class="success">{{success}}</p>{% endif %}
<form method="POST" enctype="multipart/form-data">
<label>Display Name</label>
<input name="display_name"
 value="{{user.display_name or user.username}}"
 placeholder="Your Name" maxlength="40" required>
<label>Profile Picture</label>
<input type="file" name="photo"
 accept="image/png,image/jpeg,image/gif,image/webp">
<p class="small">JPG, PNG, GIF or WEBP. Maximum 3 MB.</p>
<label>Bio</label>
<textarea name="bio" maxlength="250"
 placeholder="Write something about yourself...">{{user.bio or ''}}</textarea>
<button type="submit">SAVE PROFILE</button>
</form>
<p><a href="/chat">← Back to Chat</a></p>
</div>
</body>
</html>
"""


CHAT = """
<!DOCTYPE html>
<html>
<head>
<title>Z Chat</title>
""" + FAVICON + """
<meta name="viewport" content="width=device-width, initial-scale=1">
<script src="https://cdn.socket.io/4.8.1/socket.io.min.js"></script>
<style>
*{box-sizing:border-box}
body{margin:0;background:#0b0820;color:white;font-family:Arial;height:100vh;overflow:hidden}
.header{
 height:70px;background:#171131;border-bottom:1px solid #ffffff20;
 display:flex;align-items:center;padding:0 20px;justify-content:space-between
}
.brand{display:flex;align-items:center;gap:12px;font-size:22px;font-weight:bold}
.brand-logo{width:45px;height:45px;object-fit:contain;border-radius:10px}
.header a{color:#67e8f9;text-decoration:none;margin-left:15px}
.layout{display:grid;grid-template-columns:260px 1fr 220px;height:calc(100vh - 70px)}
.sidebar,.profile{background:#120e2b;padding:18px;overflow-y:auto}
.sidebar{border-right:1px solid #ffffff15}
.profile{border-left:1px solid #ffffff15;text-align:center}
.user{
 padding:12px;margin:8px 0;background:#ffffff0d;
 border-radius:10px;cursor:pointer;display:flex;align-items:center;gap:10px
}
.user:hover,.user.active{background:#51369a}
.user img{width:38px;height:38px;border-radius:50%;object-fit:cover}
.status{color:#4ade80;font-size:12px}
.chat{display:flex;flex-direction:column;min-width:0}
.chat-title{padding:17px;background:#171131;border-bottom:1px solid #ffffff15}
.messages{flex:1;padding:20px;overflow-y:auto;display:flex;flex-direction:column;gap:12px}
.msg{max-width:75%;padding:12px 15px;border-radius:14px;background:#292044;overflow-wrap:anywhere}
.mine{align-self:flex-end;background:#6941c6}
.theirs{align-self:flex-start}
.send{display:flex;padding:15px;background:#171131;gap:10px}
.send input{
 flex:1;min-width:0;padding:14px;border:1px solid #555;
 border-radius:10px;background:#ffffff10;color:white;font-size:15px
}
button{
 border:0;padding:12px 18px;border-radius:10px;
 background:linear-gradient(90deg,#8b5cf6,#06b6d4);
 color:white;font-weight:bold;cursor:pointer
}
.small{font-size:13px;color:#aaa}
.my-avatar{width:100px;height:100px;border-radius:50%;object-fit:cover}
.profile a{color:#67e8f9;text-decoration:none}
@media(max-width:800px){
 .layout{grid-template-columns:115px 1fr;height:calc(100vh - 70px)}
 .profile{display:none}
 .sidebar{padding:8px}
 .user{font-size:12px;padding:8px;display:block;text-align:center}
 .user img{width:38px;height:38px}
 .header{padding:0 10px}
 .header a{margin-left:7px;font-size:12px}
 .brand{font-size:17px}
 .brand-logo{width:38px;height:38px}
}
</style>
</head>
<body>
<div class="header">
 <div class="brand">
  <img src="/static/logo.jpg" class="brand-logo">
  Z CHAT
 </div>
 <div>
  <span>{{me.display_name or me.username}}</span>
  <a href="/profile">Profile</a>
  <a href="/logout">Logout</a>
 </div>
</div>

<div class="layout">
 <div class="sidebar">
  <h3>Chats</h3>
  <div id="users">
   {% for u in users %}
   <div class="user" data-username="{{u.username}}">
    <img src="{{u.photo_url}}">
    <div>
     <div>{{u.display_name or u.username}}</div>
     <div class="status" id="status-{{u.username}}">Offline</div>
    </div>
   </div>
   {% endfor %}
  </div>
 </div>

 <div class="chat">
  <div class="chat-title" id="chatTitle">Select a user to chat</div>
  <div class="messages" id="messages"></div>
  <form class="send" onsubmit="sendMessage(event)">
   <input id="messageInput" placeholder="Write a message..." autocomplete="off">
   <button type="submit">Send</button>
  </form>
 </div>

 <div class="profile">
  <img src="{{my_photo}}" class="my-avatar">
  <h3>{{me.display_name or me.username}}</h3>
  <p class="small">@{{me.username}}</p>
  <p>{{me.bio or 'No bio yet.'}}</p>
  <p class="status">● Account Active</p>
  <a href="/profile">Edit Profile</a>
 </div>
</div>

<script>
const socket = io();
const me = {{ me.username|tojson }};
let currentUser = null;

socket.on("connect", () => {
    socket.emit("join_chat", {username: me});
});

socket.on("connect_error", (error) => {
    console.error("Socket connection error:", error);
});

document.querySelectorAll(".user").forEach(element => {
    element.addEventListener("click", () => {
        openChat(element.dataset.username, element);
    });
});

function openChat(username, element) {
    currentUser = username;
    document.getElementById("chatTitle").innerText = username;

    document.querySelectorAll(".user").forEach(x => {
        x.classList.remove("active");
    });

    element.classList.add("active");
    document.getElementById("messages").innerHTML = "";

    socket.emit("load_messages", {other: username});
}

socket.on("chat_history", data => {
    const box = document.getElementById("messages");
    box.innerHTML = "";

    data.forEach(showMessage);
    box.scrollTop = box.scrollHeight;
});

function showMessage(m) {
    const box = document.getElementById("messages");
    const div = document.createElement("div");

    div.className = "msg " + (m.sender === me ? "mine" : "theirs");
    div.textContent = m.sender + ": " + m.message;

    box.appendChild(div);
    box.scrollTop = box.scrollHeight;
}

function sendMessage(e) {
    e.preventDefault();

    const input = document.getElementById("messageInput");
    const message = input.value.trim();

    if (!message || !currentUser) {
        return;
    }

    if (!socket.connected) {
        alert("Chat server is not connected. Please refresh.");
        return;
    }

    socket.emit("send_message", {
        receiver: currentUser,
        message: message
    });

    input.value = "";
}

socket.on("new_message", m => {
    if (currentUser === m.sender || currentUser === m.receiver) {
        showMessage(m);
    }
});

socket.on("user_status", data => {
    const el = document.getElementById("status-" + data.username);

    if (el) {
        el.textContent = data.online ? "Online" : "Offline";
    }
});
</script>
</body>
</html>
"""


@app.route("/")
def home():
    if session.get("username"):
        return redirect("/chat")
    return redirect("/login")


@app.route("/register", methods=["GET", "POST"])
def register():
    error = None

    if request.method == "POST":
        username = request.form["username"].strip()
        password = request.form["password"]

        if len(username) < 3 or len(password) < 4:
            error = "Username needs 3 characters and password 4 characters."
        else:
            conn = get_db()

            try:
                conn.execute(
                    "INSERT INTO users(username,password,display_name) VALUES(?,?,?)",
                    (username, generate_password_hash(password), username)
                )
                conn.commit()
                conn.close()
                return redirect("/login")

            except sqlite3.IntegrityError:
                conn.close()
                error = "Username already exists."

    return render_template_string(REGISTER, error=error)


@app.route("/login", methods=["GET", "POST"])
def login():
    error = None

    if request.method == "POST":
        username = request.form["username"].strip()
        password = request.form["password"]

        conn = get_db()
        user = conn.execute(
            "SELECT * FROM users WHERE username=?",
            (username,)
        ).fetchone()
        conn.close()

        if user and check_password_hash(user["password"], password):
            session.permanent = True
            session["username"] = username
            return redirect("/chat")

        error = "Wrong username or password."

    return render_template_string(LOGIN, error=error)


@app.route("/profile", methods=["GET", "POST"])
def profile():
    username = session.get("username")

    if not username:
        return redirect("/login")

    user = get_user(username)

    if not user:
        session.clear()
        return redirect("/login")

    error = None
    success = None

    if request.method == "POST":
        display_name = request.form.get("display_name", "").strip()
        bio = request.form.get("bio", "").strip()
        photo = request.files.get("photo")
        new_photo = None

        if not display_name or len(display_name) > 40:
            error = "Name must be between 1 and 40 characters."

        elif len(bio) > 250:
            error = "Bio must be 250 characters or less."

        else:
            if photo and photo.filename:
                if not allowed_file(photo.filename):
                    error = "Please choose JPG, PNG, GIF or WEBP."

                else:
                    ext = photo.filename.rsplit(".", 1)[1].lower()
                    filename = secure_filename(str(uuid.uuid4()) + "." + ext)
                    photo.save(os.path.join(UPLOAD_FOLDER, filename))
                    new_photo = filename

            if not error:
                conn = get_db()

                if new_photo:
                    conn.execute("""
                        UPDATE users
                        SET display_name=?,bio=?,photo=?
                        WHERE username=?
                    """, (display_name, bio, new_photo, username))

                else:
                    conn.execute("""
                        UPDATE users
                        SET display_name=?,bio=?
                        WHERE username=?
                    """, (display_name, bio, username))

                conn.commit()
                conn.close()

                success = "Profile updated successfully!"
                user = get_user(username)

    return render_template_string(
        PROFILE,
        user=user,
        photo=photo_url(user),
        error=error,
        success=success
    )


@app.route("/chat")
def chat():
    username = session.get("username")

    if not username:
        return redirect("/login")

    me = get_user(username)

    # Database-এ user না থাকলে session মুছে Login-এ পাঠাবে
    if not me:
        session.clear()
        return redirect("/login")

    conn = get_db()

    rows = conn.execute(
        "SELECT * FROM users WHERE username!=? ORDER BY username",
        (username,)
    ).fetchall()

    conn.close()

    users = []

    for u in rows:
        item = dict(u)
        item["photo_url"] = photo_url(u)
        users.append(item)

    return render_template_string(
        CHAT,
        me=me,
        users=users,
        my_photo=photo_url(me)
    )


@app.route("/logout")
def logout():
    session.clear()
    return redirect("/login")


@socketio.on("join_chat")
def on_join(data):
    username = session.get("username")

    if not username or not isinstance(data, dict):
        return

    if data.get("username") != username:
        return

    active_sessions[request.sid] = username
    join_room(username)

    emit(
        "user_status",
        {"username": username, "online": True},
        broadcast=True
    )


@socketio.on("disconnect")
def on_disconnect():
    username = active_sessions.pop(request.sid, None)

    if username and username not in active_sessions.values():
        emit(
            "user_status",
            {"username": username, "online": False},
            broadcast=True
        )


@socketio.on("load_messages")
def load_messages(data):
    username = session.get("username")

    if not username or not isinstance(data, dict):
        return

    other = data.get("other")

    if not other or not isinstance(other, str):
        return

    conn = get_db()

    rows = conn.execute("""
        SELECT sender,receiver,message FROM messages
        WHERE (sender=? AND receiver=?)
        OR (sender=? AND receiver=?)
        ORDER BY id
    """, (username, other, other, username)).fetchall()

    conn.close()

    emit("chat_history", [dict(row) for row in rows])


@socketio.on("send_message")
def send_message(data):
    sender = session.get("username")

    if not sender or not isinstance(data, dict):
        return

    receiver = data.get("receiver")
    message = data.get("message", "")

    if not isinstance(receiver, str) or not isinstance(message, str):
        return

    message = message.strip()

    if not receiver or not message or len(message) > 5000:
        return

    if receiver == sender:
        return

    conn = get_db()

    exists = conn.execute(
        "SELECT id FROM users WHERE username=?",
        (receiver,)
    ).fetchone()

    if not exists:
        conn.close()
        return

    conn.execute(
        "INSERT INTO messages(sender,receiver,message) VALUES(?,?,?)",
        (sender, receiver, message)
    )

    conn.commit()
    conn.close()

    payload = {
        "sender": sender,
        "receiver": receiver,
        "message": message
    }

    emit("new_message", payload, to=sender)
    emit("new_message", payload, to=receiver)


if __name__ == "__main__":
    print("Z Chat server starting...")

    socketio.run(
        app,
        host="0.0.0.0",
        port=int(os.environ.get("PORT", 5000)),
        debug=False
    )
