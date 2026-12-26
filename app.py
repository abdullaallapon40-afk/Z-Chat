from flask import Flask, request, redirect, session, render_template_string, jsonify, url_for
from flask_socketio import SocketIO, emit, join_room
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.utils import secure_filename
from datetime import timedelta
import os
import uuid
import sqlite3

# -------------------------
# CONFIGURATION
# -------------------------
DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()
USE_POSTGRES = bool(DATABASE_URL)

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "change-this-secret-key")
app.permanent_session_lifetime = timedelta(days=365)
app.config["MAX_CONTENT_LENGTH"] = 3 * 1024 * 1024

socketio = SocketIO(app, cors_allowed_origins="*", async_mode="threading")

UPLOAD_FOLDER = os.path.join("static", "uploads")
os.makedirs(UPLOAD_FOLDER, exist_ok=True)

ALLOWED_EXTENSIONS = {"png", "jpg", "jpeg", "gif", "webp"}
active_sessions = {}
FAVICON = '<link rel="icon" type="image/jpeg" href="/static/logo.jpg">'

if USE_POSTGRES:
    import psycopg2
    import psycopg2.extras


# -------------------------
# DATABASE
# -------------------------
class DB:
    def __init__(self):
        if USE_POSTGRES:
            url = DATABASE_URL.replace("postgres://", "postgresql://", 1)
            self.con = psycopg2.connect(
                url,
                cursor_factory=psycopg2.extras.RealDictCursor,
                connect_timeout=10
            )
        else:
            self.con = sqlite3.connect(
                os.environ.get("DB_PATH", "zchat.db"),
                timeout=30
            )
            self.con.row_factory = sqlite3.Row

    def execute(self, sql, params=()):
        if USE_POSTGRES:
            cur = self.con.cursor()
            cur.execute(sql.replace("?", "%s"), params)
            return cur
        return self.con.execute(sql, params)

    def commit(self):
        self.con.commit()

    def close(self):
        self.con.close()


def get_db():
    return DB()


def init_db():
    db = get_db()
    try:
        db.execute("""
            CREATE TABLE IF NOT EXISTS users(
                id BIGSERIAL PRIMARY KEY,
                username TEXT UNIQUE NOT NULL,
                password TEXT NOT NULL,
                display_name TEXT,
                bio TEXT,
                photo TEXT
            )
        """ if USE_POSTGRES else """
            CREATE TABLE IF NOT EXISTS users(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT UNIQUE NOT NULL,
                password TEXT NOT NULL,
                display_name TEXT,
                bio TEXT,
                photo TEXT
            )
        """)

        db.execute("""
            CREATE TABLE IF NOT EXISTS messages(
                id BIGSERIAL PRIMARY KEY,
                sender TEXT NOT NULL,
                receiver TEXT NOT NULL,
                message TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """ if USE_POSTGRES else """
            CREATE TABLE IF NOT EXISTS messages(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                sender TEXT NOT NULL,
                receiver TEXT NOT NULL,
                message TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        db.execute("""
            CREATE TABLE IF NOT EXISTS chat_preferences(
                owner TEXT NOT NULL,
                other_user TEXT NOT NULL,
                blocked INTEGER NOT NULL DEFAULT 0,
                archived INTEGER NOT NULL DEFAULT 0,
                hidden INTEGER NOT NULL DEFAULT 0,
                pinned INTEGER NOT NULL DEFAULT 0,
                muted INTEGER NOT NULL DEFAULT 0,
                favorite INTEGER NOT NULL DEFAULT 0,
                unread INTEGER NOT NULL DEFAULT 0,
                clear_before_id BIGINT NOT NULL DEFAULT 0,
                PRIMARY KEY(owner, other_user)
            )
        """)

        # Safe migrations for existing PostgreSQL and SQLite databases.
        if USE_POSTGRES:
            for name, sql_type in (
                ("blocked", "INTEGER"), ("archived", "INTEGER"),
                ("hidden", "INTEGER"), ("pinned", "INTEGER"),
                ("muted", "INTEGER"), ("favorite", "INTEGER"),
                ("unread", "INTEGER"), ("clear_before_id", "BIGINT")
            ):
                db.execute(
                    f"ALTER TABLE chat_preferences ADD COLUMN IF NOT EXISTS "
                    f"{name} {sql_type} NOT NULL DEFAULT 0"
                )
        else:
            columns = {
                row["name"] for row in
                db.execute("PRAGMA table_info(chat_preferences)").fetchall()
            }
            for name, sql_type in (
                ("blocked", "INTEGER"), ("archived", "INTEGER"),
                ("hidden", "INTEGER"), ("pinned", "INTEGER"),
                ("muted", "INTEGER"), ("favorite", "INTEGER"),
                ("unread", "INTEGER"), ("clear_before_id", "INTEGER")
            ):
                if name not in columns:
                    db.execute(
                        f"ALTER TABLE chat_preferences ADD COLUMN "
                        f"{name} {sql_type} NOT NULL DEFAULT 0"
                    )

        db.execute("""
            CREATE TABLE IF NOT EXISTS chat_lists(
                id BIGSERIAL PRIMARY KEY,
                owner TEXT NOT NULL,
                list_name TEXT NOT NULL,
                other_user TEXT NOT NULL,
                UNIQUE(owner, list_name, other_user)
            )
        """ if USE_POSTGRES else """
            CREATE TABLE IF NOT EXISTS chat_lists(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                owner TEXT NOT NULL,
                list_name TEXT NOT NULL,
                other_user TEXT NOT NULL,
                UNIQUE(owner, list_name, other_user)
            )
        """)

        db.execute("""
            CREATE TABLE IF NOT EXISTS user_reports(
                id BIGSERIAL PRIMARY KEY,
                reporter TEXT NOT NULL,
                reported_user TEXT NOT NULL,
                reason TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """ if USE_POSTGRES else """
            CREATE TABLE IF NOT EXISTS user_reports(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                reporter TEXT NOT NULL,
                reported_user TEXT NOT NULL,
                reason TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        db.execute("""
            CREATE TABLE IF NOT EXISTS deleted_messages(
                owner TEXT NOT NULL,
                message_id BIGINT NOT NULL,
                PRIMARY KEY(owner, message_id)
            )
        """ if USE_POSTGRES else """
            CREATE TABLE IF NOT EXISTS deleted_messages(
                owner TEXT NOT NULL,
                message_id INTEGER NOT NULL,
                PRIMARY KEY(owner, message_id)
            )
        """)

        db.execute("""
            UPDATE users SET display_name=username
            WHERE display_name IS NULL OR display_name=''
        """)
        db.commit()
    finally:
        db.close()


init_db()


# -------------------------
# HELPERS
# -------------------------
def get_user(username):
    if not username:
        return None
    db = get_db()
    try:
        return db.execute(
            "SELECT * FROM users WHERE username=?", (username,)
        ).fetchone()
    finally:
        db.close()


def photo_url(user_or_photo):
    if isinstance(user_or_photo, str):
        saved = user_or_photo
    elif user_or_photo:
        saved = user_or_photo["photo"]
    else:
        saved = None

    if saved:
        if saved.startswith(("https://", "http://")):
            return saved
        return url_for("static", filename="uploads/" + saved)
    return url_for("static", filename="logo.jpg")


def current_username():
    username = session.get("username")
    return username if get_user(username) else None


def ensure_preference(db, owner, other):
    db.execute("""
        INSERT INTO chat_preferences(owner, other_user)
        VALUES(?, ?)
        ON CONFLICT(owner, other_user) DO NOTHING
    """, (owner, other))


def get_preference(db, owner, other):
    ensure_preference(db, owner, other)
    row = db.execute("""
        SELECT * FROM chat_preferences
        WHERE owner=? AND other_user=?
    """, (owner, other)).fetchone()
    return dict(row) if row else {}


def blocked_either_way(db, user_a, user_b):
    return bool(db.execute("""
        SELECT 1 FROM chat_preferences
        WHERE blocked=1 AND
        ((owner=? AND other_user=?) OR
         (owner=? AND other_user=?))
        LIMIT 1
    """, (user_a, user_b, user_b, user_a)).fetchone())


def chat_room_name(user1, user2):
    return "chat:" + ":".join(sorted([user1, user2]))


def json_error(message, status=400):
    return jsonify({"error": message}), status


# -------------------------
# LOGIN / REGISTER TEMPLATES
# -------------------------
LOGIN = """<!doctype html>
<html><head><title>Z Chat - Login</title>""" + FAVICON + """
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
*{box-sizing:border-box}
body{margin:0;min-height:100vh;display:grid;place-items:center;background:linear-gradient(135deg,#09051b,#17103c);font-family:Arial;color:white;padding:20px}
.card{width:100%;max-width:400px;padding:32px 26px;background:#ffffff10;border:1px solid #ffffff20;border-radius:22px;text-align:center}
.logo{width:105px;height:105px;object-fit:contain;border-radius:18px}
h1{color:#a78bfa} p{color:#bbb}
input{width:100%;padding:14px;margin:9px 0;border:1px solid #555;border-radius:10px;background:#ffffff12;color:white;font-size:16px}
button{padding:12px 16px;border:0;border-radius:10px;background:linear-gradient(90deg,#8b5cf6,#06b6d4);color:white;font-weight:bold;cursor:pointer}
.primary{width:100%;margin-top:12px;font-size:16px}
a{color:#67e8f9;text-decoration:none}.error{color:#fb7185}
</style></head><body><div class="card">
<img src="/static/logo.jpg" class="logo"><h1>Z CHAT</h1><p>Welcome back! Login to continue.</p>
{% if error %}<p class="error">{{error}}</p>{% endif %}
<form method="POST"><input name="username" placeholder="Username" required>
<input name="password" type="password" placeholder="Password" required>
<button class="primary">LOGIN</button></form>
<p>Don't have an account? <a href="/register">Create Account</a></p>
</div></body></html>"""

REGISTER = """<!doctype html>
<html><head><title>Z Chat - Register</title>""" + FAVICON + """
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
*{box-sizing:border-box}
body{margin:0;min-height:100vh;display:grid;place-items:center;background:linear-gradient(135deg,#09051b,#17103c);font-family:Arial;color:white;padding:20px}
.card{width:100%;max-width:400px;padding:32px 26px;background:#ffffff10;border:1px solid #ffffff20;border-radius:22px;text-align:center}
.logo{width:105px;height:105px;object-fit:contain;border-radius:18px}
h1{color:#a78bfa} p{color:#bbb}
input{width:100%;padding:14px;margin:9px 0;border:1px solid #555;border-radius:10px;background:#ffffff12;color:white;font-size:16px}
button{width:100%;padding:14px;margin-top:12px;border:0;border-radius:10px;background:linear-gradient(90deg,#8b5cf6,#06b6d4);color:white;font-weight:bold;cursor:pointer}
a{color:#67e8f9;text-decoration:none}.error{color:#fb7185}
</style></head><body><div class="card">
<img src="/static/logo.jpg" class="logo"><h1>CREATE ACCOUNT</h1><p>Join Z Chat today</p>
{% if error %}<p class="error">{{error}}</p>{% endif %}
<form method="POST"><input name="username" placeholder="Choose Username" required>
<input name="password" type="password" placeholder="Choose Password" required>
<button>REGISTER</button></form>
<p>Already have an account? <a href="/login">Login</a></p>
</div></body></html>"""

PROFILE = """<!doctype html>
<html><head><title>My Profile - Z Chat</title>""" + FAVICON + """
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
*{box-sizing:border-box}
body{margin:0;min-height:100vh;padding:20px;background:linear-gradient(135deg,#09051b,#17103c);color:white;font-family:Arial}
.card{max-width:480px;margin:35px auto;padding:28px;background:#ffffff10;border:1px solid #ffffff25;border-radius:22px;text-align:center}
.logo{width:55px;height:55px;object-fit:contain}
.avatar{width:125px;height:125px;border-radius:50%;object-fit:cover;border:3px solid #9b7bff;margin:15px}
input,textarea{width:100%;padding:13px;margin:9px 0;border:1px solid #555;border-radius:10px;background:#ffffff12;color:white;font-size:15px}
textarea{height:100px}
button{width:100%;padding:14px;margin-top:12px;border:0;border-radius:10px;background:linear-gradient(90deg,#8b5cf6,#06b6d4);color:white;font-weight:bold;cursor:pointer}
a{color:#67e8f9;text-decoration:none}.small{color:#aaa;font-size:13px}
.error{color:#fb7185}.success{color:#4ade80}.share{background:linear-gradient(90deg,#059669,#06b6d4)}
</style></head><body><div class="card">
<img src="/static/logo.jpg" class="logo"><h2>MY PROFILE</h2>
<img src="{{photo}}" class="avatar"><p>@{{user.username}}</p>
{% if error %}<p class="error">{{error}}</p>{% endif %}
{% if success %}<p class="success">{{success}}</p>{% endif %}
<form method="POST" enctype="multipart/form-data">
<label>Display Name</label><input name="display_name" value="{{user.display_name or user.username}}" maxlength="40" required>
<label>Profile Picture</label><input type="file" name="photo" accept="image/png,image/jpeg,image/gif,image/webp">
<p class="small">Maximum 3 MB.</p><label>Bio</label>
<textarea name="bio" maxlength="250">{{user.bio or ''}}</textarea><button>SAVE PROFILE</button></form>
<button class="share" type="button" onclick="shareProfile()">SHARE PROFILE</button>
<p class="small" id="shareStatus"></p>
<p><a href="{{public_path}}" target="_blank">View Public Profile</a></p><p><a href="/chat">← Back to Chat</a></p>
</div>
<script>
async function shareProfile(){
 const link=window.location.origin+{{public_path|tojson}};
 const status=document.getElementById('shareStatus');
 try{
  if(navigator.share) await navigator.share({title:'Z Chat Profile',url:link});
  else if(navigator.clipboard && window.isSecureContext){await navigator.clipboard.writeText(link);status.textContent='Profile link copied!';}
  else window.prompt('Copy your profile link:',link);
 }catch(e){if(e.name!=='AbortError')status.textContent='Could not share profile.';}
}
</script></body></html>"""

PUBLIC_PROFILE = """<!doctype html>
<html><head><title>{{user.display_name or user.username}} - Z Chat</title>""" + FAVICON + """
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta property="og:title" content="{{user.display_name or user.username}} - Z Chat">
<meta property="og:description" content="{{user.bio or 'Connect with me on Z Chat.'}}">
<meta property="og:image" content="{{absolute_photo}}">
<style>
*{box-sizing:border-box}
body{margin:0;min-height:100vh;padding:20px;background:linear-gradient(135deg,#09051b,#17103c);color:white;font-family:Arial;display:grid;place-items:center}
.card{width:100%;max-width:430px;padding:30px;background:#ffffff10;border:1px solid #ffffff25;border-radius:22px;text-align:center}
.logo{width:55px;height:55px;object-fit:contain}
.avatar{width:135px;height:135px;border-radius:50%;object-fit:cover;border:3px solid #9b7bff;margin:18px}
h1{color:#c4b5fd}.bio{color:#ddd;white-space:pre-wrap;overflow-wrap:anywhere;line-height:1.5}
button{width:100%;padding:14px;margin-top:12px;border:0;border-radius:10px;background:linear-gradient(90deg,#8b5cf6,#06b6d4);color:white;font-weight:bold;cursor:pointer}
a{color:#67e8f9;text-decoration:none}.small{color:#aaa;font-size:13px}
</style></head><body><main class="card">
<img src="/static/logo.jpg" class="logo"><h1>Z CHAT</h1>
<img src="{{photo}}" class="avatar"><h2>{{user.display_name or user.username}}</h2>
<p class="small">@{{user.username}}</p><p class="bio">{{user.bio or 'No bio yet.'}}</p>
<button onclick="sharePublicProfile()">SHARE PROFILE</button><p id="status" class="small"></p>
<p><a href="/register">Join Z Chat</a></p></main>
<script>
async function sharePublicProfile(){
 const link=window.location.href,status=document.getElementById('status');
 try{
  if(navigator.share) await navigator.share({title:document.title,url:link});
  else if(navigator.clipboard && window.isSecureContext){await navigator.clipboard.writeText(link);status.textContent='Profile link copied!';}
  else window.prompt('Copy profile link:',link);
 }catch(e){if(e.name!=='AbortError')status.textContent='Unable to share this link.';}
}
</script></body></html>"""


# -------------------------
# CHAT TEMPLATE
# -------------------------
CHAT = r"""<!DOCTYPE html>
<html lang="en"><head>
<meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Z Chat</title><script src="https://cdn.socket.io/4.8.1/socket.io.min.js"></script>
<style>
*{box-sizing:border-box}
body{margin:0;background:#eef2f7;font-family:Arial,sans-serif;color:#172033}
header{height:60px;background:#075e54;color:white;display:flex;align-items:center;justify-content:space-between;padding:0 16px}
header a{color:white;text-decoration:none;margin-left:14px;font-size:14px}
.app{height:calc(100vh - 60px);display:grid;grid-template-columns:300px 1fr;max-width:1200px;margin:auto;background:white}
.sidebar{border-right:1px solid #ddd;overflow-y:auto}.side-title{padding:16px;font-weight:bold;border-bottom:1px solid #eee}
.tabs{display:flex;gap:6px;padding:10px}.tabs button{flex:1;border:0;padding:9px;border-radius:8px;background:#eee;cursor:pointer}
.tabs button.active{background:#075e54;color:white}
.user{display:flex;align-items:center;gap:10px;padding:12px;border-bottom:1px solid #f0f0f0;cursor:pointer;position:relative}
.user:hover{background:#f4f8f7}.avatar{width:42px;height:42px;border-radius:50%;object-fit:cover;background:#ddd}
.user-info{flex:1;min-width:0}.user-info strong{display:block;overflow:hidden;text-overflow:ellipsis}.user-info small{color:#777}
.menu-btn{border:0;background:transparent;font-size:22px;cursor:pointer}
.user-menu{position:absolute;right:8px;top:42px;background:white;box-shadow:0 3px 15px #0003;border-radius:9px;z-index:20;min-width:205px;padding:5px}
.user-menu button{display:block;width:100%;text-align:left;padding:10px;border:0;background:white;cursor:pointer;border-radius:5px}
.user-menu button:hover{background:#eee}
.chat{display:flex;flex-direction:column;min-width:0}.chat-head{height:65px;padding:10px 16px;border-bottom:1px solid #eee;display:flex;align-items:center;gap:10px}
.chat-head strong{flex:1}.messages{flex:1;overflow-y:auto;padding:18px;background:#e9eff2;display:flex;flex-direction:column;gap:9px}
.msg{max-width:78%;padding:10px 12px;border-radius:12px;background:white;overflow-wrap:anywhere;position:relative}
.msg.mine{align-self:flex-end;background:#d9fdd3}.msg small{display:block;color:#777;font-size:10px;margin-top:5px}
.msg button{border:0;background:transparent;color:#777;cursor:pointer;font-size:11px;margin-left:8px}
.send{display:flex;padding:12px;gap:8px;border-top:1px solid #eee}
.send input{flex:1;min-width:0;padding:13px;border:1px solid #ddd;border-radius:22px;outline:none}
.send button{background:#075e54;color:white;border:0;border-radius:22px;padding:0 22px;cursor:pointer}
.empty{margin:auto;color:#888;text-align:center;padding:20px}.status{font-size:12px;color:#777}
@media(max-width:650px){
.app{grid-template-columns:115px 1fr}.side-title{padding:12px 5px;font-size:14px}
.tabs{padding:5px;flex-direction:column}.tabs button{padding:7px;font-size:11px}
.user{padding:9px 5px;gap:4px;flex-wrap:wrap}.avatar{width:30px;height:30px}
.user-info{font-size:11px}.user-info small{font-size:9px}.menu-btn{font-size:18px}
.msg{max-width:90%}header{padding:0 9px}header a{margin-left:7px;font-size:12px}
}
</style></head><body>
<header><strong>💬 Z Chat</strong><div><a href="/profile">Profile</a><a href="/logout">Logout</a></div></header>
<div class="app"><aside class="sidebar">
<div class="side-title">Chats</div><div class="tabs">
<button class="active" onclick="showTab('active',this)">Chats</button>
<button onclick="showTab('archived',this)">Archive</button></div>
<div id="userList"></div></aside>
<main class="chat"><div class="chat-head">
<img id="chatAvatar" class="avatar" src="" style="display:none">
<strong id="chatTitle">Select a chat</strong><span id="chatStatus" class="status"></span></div>
<div id="messages" class="messages"><div class="empty">কথা শুরু করতে একজন user নির্বাচন করো</div></div>
<form class="send" onsubmit="sendMessage(event)">
<input id="messageInput" placeholder="Write a message..." autocomplete="off">
<button type="submit">Send</button></form></main></div>
<script>
const socket=io();let currentChat=null,currentTab='active',usersCache=[];
async function api(url,data=null){
 const options=data?{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(data)}:{};
 const response=await fetch(url,options);let result={};try{result=await response.json()}catch(e){}
 if(!response.ok||result.error)throw new Error(result.error||'Request failed');return result;
}
function escapeHTML(value){return String(value??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));}
async function showTab(tab,button){
 currentTab=tab;document.querySelectorAll('.tabs button').forEach(b=>b.classList.remove('active'));
 if(button)button.classList.add('active');await loadChats();
}
async function loadChats(){
 const list=document.getElementById('userList');list.innerHTML='<div class="empty">Loading...</div>';
 try{
  const data=await api('/api/chats?tab='+encodeURIComponent(currentTab));usersCache=data.users||[];list.innerHTML='';
  if(!usersCache.length){list.innerHTML='<div class="empty">No chats found</div>';return;}
  usersCache.forEach(u=>{
   const item=document.createElement('div');item.className='user';const photo=u.photo||'';
   const flags=[u.pinned?'📌':'',u.favorite?'⭐':'',u.unread?'🔵':'',u.muted?'🔕':''].filter(Boolean).join(' ');
   item.innerHTML=`<img class="avatar" src="${escapeHTML(photo)}" onerror="this.style.visibility='hidden'">
    <div class="user-info"><strong>${escapeHTML(u.display_name||u.username)}</strong><small>${escapeHTML(flags||u.username)}</small></div>
    <button class="menu-btn" type="button" aria-label="User menu">⋮</button>`;
   item.querySelector('.user-info').addEventListener('click',()=>openChat(u.username,u.display_name||u.username,photo));
   item.querySelector('.menu-btn').addEventListener('click',e=>{e.stopPropagation();showUserMenu(e,u,item);});
   list.appendChild(item);
  });
 }catch(err){list.innerHTML='<div class="empty">'+escapeHTML(err.message)+'</div>';}
}
function showUserMenu(ev,u,el){
 document.querySelectorAll('.user-menu').forEach(m=>m.remove());const menu=document.createElement('div');menu.className='user-menu';
 const entries=[[u.archived?'Restore Chat':'Archive Chat','archive'],[u.muted?'Unmute Notifications':'Mute Notifications','mute'],
 [u.pinned?'Unpin Chat':'Pin Chat','pin'],['Mark as Unread','unread'],
 [u.favorite?'Remove Favourite':'Add to Favourites','favorite'],['Add to List','list'],
 [u.blocked?'Unblock User':'Block User','block'],['Clear Chat for Me','clear']];
 entries.forEach(([label,action])=>{const b=document.createElement('button');b.type='button';b.textContent=label;
 b.addEventListener('click',async e=>{e.stopPropagation();menu.remove();await runUserMenuAction(action,u.username);});menu.appendChild(b);});
 el.appendChild(menu);
}
async function runUserMenuAction(action,username){
 try{
  if(action==='list'){const name=prompt('List name লিখো:');if(!name||!name.trim())return;await api('/api/lists/add',{username,list_name:name.trim()});}
  else{await api('/api/action',{action,username});if(action==='clear'&&username===currentChat)await loadMessages();}
  await loadChats();
 }catch(err){alert(err.message);}
}
async function openChat(username,displayName,photo){
 currentChat=username;document.getElementById('chatTitle').textContent=displayName||username;
 const avatar=document.getElementById('chatAvatar');if(photo){avatar.src=photo;avatar.style.display='block';}else avatar.style.display='none';
 document.getElementById('messages').innerHTML='<div class="empty">Loading messages...</div>';
 try{
  const data=await api('/api/state/'+encodeURIComponent(username));document.getElementById('chatStatus').textContent=data.online?'Online':'Offline';
  socket.emit('join_chat',{username});await loadMessages();await api('/api/action',{action:'read',username});loadChats();
 }catch(err){document.getElementById('messages').innerHTML='<div class="empty">'+escapeHTML(err.message)+'</div>';}
}
async function loadMessages(){
 if(!currentChat)return;
 try{const data=await api('/api/messages/'+encodeURIComponent(currentChat));const box=document.getElementById('messages');box.innerHTML='';
 (data.messages||[]).forEach(showMessage);box.scrollTop=box.scrollHeight;}
 catch(err){document.getElementById('messages').innerHTML='<div class="empty">'+escapeHTML(err.message)+'</div>';}
}
function showMessage(m){
 const box=document.getElementById('messages'),mine=!!m.mine,div=document.createElement('div');div.className='msg'+(mine?' mine':'');div.dataset.id=m.id;
 div.innerHTML=`<span>${escapeHTML(m.message)}</span><small>${escapeHTML(m.created_at||'')}${mine?'<button type="button" class="delete-message">Delete for me</button>':''}</small>`;
 const del=div.querySelector('.delete-message');if(del)del.addEventListener('click',async()=>{
  if(!confirm('এই মেসেজটি শুধু তোমার chat থেকে মুছবে?'))return;
  try{await api('/api/messages/delete',{message_id:m.id});div.remove();}catch(err){alert(err.message);}
 });box.appendChild(div);
}
async function sendMessage(event){
 event.preventDefault();const input=document.getElementById('messageInput'),message=input.value.trim();
 if(!currentChat||!message)return;socket.emit('send_message',{username:currentChat,message});input.value='';
}
socket.on('new_message',data=>{if(data&&data.username===currentChat)loadMessages();loadChats();});
socket.on('message_error',data=>alert((data&&data.error)||'Message could not be sent.'));
socket.on('connect',()=>{if(currentChat)socket.emit('join_chat',{username:currentChat});});
document.addEventListener('click',e=>{if(!e.target.closest('.user-menu')&&!e.target.closest('.menu-btn'))document.querySelectorAll('.user-menu').forEach(m=>m.remove());});
loadChats();
</script></body></html>"""


# -------------------------
# ROUTES
# -------------------------
@app.route("/")
def home():
    return redirect("/chat" if current_username() else "/login")


@app.route("/register", methods=["GET", "POST"])
def register():
    error = None
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        if len(username) < 3 or len(username) > 30 or len(password) < 4:
            error = "Username must be 3-30 characters and password at least 4 characters."
        else:
            db = get_db()
            try:
                db.execute(
                    "INSERT INTO users(username,password,display_name) VALUES(?,?,?)",
                    (username, generate_password_hash(password), username)
                )
                db.commit()
                return redirect("/login")
            except Exception as exc:
                if USE_POSTGRES and getattr(exc, "pgcode", None) == "23505":
                    error = "Username already exists."
                elif not USE_POSTGRES and isinstance(exc, sqlite3.IntegrityError):
                    error = "Username already exists."
                else:
                    app.logger.exception("Registration failed")
                    error = "Could not create account. Please try again."
            finally:
                db.close()
    return render_template_string(REGISTER, error=error)


@app.route("/login", methods=["GET", "POST"])
def login():
    error = None
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        user = get_user(username)
        if user and check_password_hash(user["password"], password):
            session.clear()
            session.permanent = True
            session["username"] = username
            return redirect("/chat")
        error = "Wrong username or password."
    return render_template_string(LOGIN, error=error)


@app.route("/profile", methods=["GET", "POST"])
def profile():
    username = current_username()
    if not username:
        session.clear()
        return redirect("/login")
    user = get_user(username)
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
            ext = photo.filename.rsplit(".", 1)[-1].lower() if "." in photo.filename else ""
            if ext not in ALLOWED_EXTENSIONS:
                error = "Please choose JPG, PNG, GIF or WEBP."
            else:
                cloud_name = os.environ.get("CLOUDINARY_CLOUD_NAME", "").strip()
                cloud_key = os.environ.get("CLOUDINARY_API_KEY", "").strip()
                cloud_secret = os.environ.get("CLOUDINARY_API_SECRET", "").strip()
                if cloud_name and cloud_key and cloud_secret:
                    try:
                        import cloudinary
                        import cloudinary.uploader
                        cloudinary.config(
                            cloud_name=cloud_name, api_key=cloud_key,
                            api_secret=cloud_secret, secure=True
                        )
                        uploaded = cloudinary.uploader.upload(
                            photo, folder="z-chat/profile-pictures",
                            public_id="user_" + secure_filename(username),
                            overwrite=True, resource_type="image"
                        )
                        new_photo = uploaded.get("secure_url")
                        if not new_photo:
                            error = "Image upload failed."
                    except Exception:
                        app.logger.exception("Cloudinary upload failed")
                        error = "Profile picture upload failed. Check Cloudinary settings."
                else:
                    local_name = secure_filename(str(uuid.uuid4()) + "." + ext)
                    photo.save(os.path.join(UPLOAD_FOLDER, local_name))
                    new_photo = local_name

        if not error:
            db = get_db()
            try:
                if new_photo:
                    db.execute(
                        "UPDATE users SET display_name=?,bio=?,photo=? WHERE username=?",
                        (name, bio, new_photo, username)
                    )
                else:
                    db.execute(
                        "UPDATE users SET display_name=?,bio=? WHERE username=?",
                        (name, bio, username)
                    )
                db.commit()
                success = "Profile updated successfully!"
                user = get_user(username)
            finally:
                db.close()

    public_path = url_for("public_profile", username=username)
    return render_template_string(
        PROFILE, user=user, photo=photo_url(user),
        public_path=public_path, error=error, success=success
    )


@app.route("/u/<username>")
def public_profile(username):
    user = get_user(username)
    if not user:
        return "Profile not found.", 404
    photo = photo_url(user)
    absolute_photo = request.url_root.rstrip("/") + photo
    return render_template_string(
        PUBLIC_PROFILE, user=user, photo=photo, absolute_photo=absolute_photo
    )


@app.route("/chat")
def chat_page():
    if not current_username():
        return redirect(url_for("login"))
    return render_template_string(CHAT)


# -------------------------
# CHAT API
# -------------------------
@app.route("/api/chats")
def api_chats():
    owner = current_username()
    if not owner:
        return json_error("Please login", 401)
    tab = request.args.get("tab", "active")
    db = get_db()
    try:
        rows = db.execute("""
            SELECT username, display_name, photo FROM users
            WHERE username != ? ORDER BY display_name
        """, (owner,)).fetchall()
        users = []
        for row in rows:
            other = row["username"]
            p = get_preference(db, owner, other)
            archived, hidden = bool(p.get("archived", 0)), bool(p.get("hidden", 0))
            if tab == "archived":
                if not archived:
                    continue
            elif archived or hidden:
                continue
            users.append({
                "username": other,
                "display_name": row["display_name"] or other,
                "photo": photo_url(row["photo"]) if row["photo"] else "",
                "archived": archived, "hidden": hidden,
                "blocked": bool(p.get("blocked", 0)),
                "pinned": bool(p.get("pinned", 0)),
                "muted": bool(p.get("muted", 0)),
                "favorite": bool(p.get("favorite", 0)),
                "unread": bool(p.get("unread", 0))
            })
        users.sort(key=lambda u: (
            not u["pinned"], not u["favorite"], u["display_name"].lower()
        ))
        return jsonify({"users": users})
    finally:
        db.close()


@app.route("/api/state/<username>")
def api_user_state(username):
    owner = current_username()
    if not owner:
        return json_error("Please login", 401)
    if not get_user(username):
        return json_error("User not found", 404)
    return jsonify({"username": username, "online": username in active_sessions})


@app.route("/api/messages/<username>")
def api_messages(username):
    owner = current_username()
    if not owner:
        return json_error("Please login", 401)
    if not get_user(username) or username == owner:
        return json_error("User not found", 404)
    db = get_db()
    try:
        if blocked_either_way(db, owner, username):
            return json_error("এই user-এর সাথে chat করা যাচ্ছে না", 403)
        p = get_preference(db, owner, username)
        clear_id = p.get("clear_before_id") or 0
        rows = db.execute("""
            SELECT m.id,m.sender,m.receiver,m.message,m.created_at
            FROM messages m
            WHERE ((m.sender=? AND m.receiver=?) OR (m.sender=? AND m.receiver=?))
              AND m.id > ?
              AND NOT EXISTS (
                SELECT 1 FROM deleted_messages d
                WHERE d.owner=? AND d.message_id=m.id
              )
            ORDER BY m.id ASC
        """, (owner, username, username, owner, clear_id, owner)).fetchall()
        return jsonify({"messages": [{
            "id": row["id"], "sender": row["sender"],
            "receiver": row["receiver"], "message": row["message"],
            "created_at": str(row["created_at"] or ""),
            "mine": row["sender"] == owner
        } for row in rows]})
    finally:
        db.close()


@app.route("/api/action", methods=["POST"])
def api_action():
    owner = current_username()
    if not owner:
        return json_error("Please login", 401)
    data = request.get_json(silent=True) or {}
    action = str(data.get("action", "")).strip()
    other = str(data.get("username", "")).strip()
    if not other or other == owner or not get_user(other):
        return json_error("Invalid user", 400)

    db = get_db()
    try:
        ensure_preference(db, owner, other)
        fields = {
            "archive": "archived", "mute": "muted",
            "pin": "pinned", "favorite": "favorite", "block": "blocked"
        }
        if action in fields:
            column = fields[action]
            row = get_preference(db, owner, other)
            value = 0 if bool(row.get(column, 0)) else 1
            db.execute(
                f"UPDATE chat_preferences SET {column}=? WHERE owner=? AND other_user=?",
                (value, owner, other)
            )
            db.commit()
            return jsonify({"success": True, "value": value})
        elif action in ("unread", "read"):
            db.execute(
                "UPDATE chat_preferences SET unread=? WHERE owner=? AND other_user=?",
                (1 if action == "unread" else 0, owner, other)
            )
        elif action == "clear":
            row = db.execute("""
                SELECT COALESCE(MAX(id),0) AS last_id FROM messages
                WHERE (sender=? AND receiver=?) OR (sender=? AND receiver=?)
            """, (owner, other, other, owner)).fetchone()
            db.execute("""
                UPDATE chat_preferences SET clear_before_id=?
                WHERE owner=? AND other_user=?
            """, (row["last_id"] if row else 0, owner, other))
        elif action == "hide":
            db.execute(
                "UPDATE chat_preferences SET hidden=1 WHERE owner=? AND other_user=?",
                (owner, other)
            )
        elif action == "restore":
            db.execute("""
                UPDATE chat_preferences SET hidden=0,archived=0
                WHERE owner=? AND other_user=?
            """, (owner, other))
        elif action == "report":
            reason = str(data.get("reason", "Other"))[:500]
            db.execute("""
                INSERT INTO user_reports(reporter,reported_user,reason)
                VALUES(?,?,?)
            """, (owner, other, reason))
        else:
            return json_error("Unknown action", 400)
        db.commit()
        return jsonify({"success": True})
    finally:
        db.close()


# -------------------------
# CUSTOM CHAT LISTS
# -------------------------
@app.route("/api/lists/add", methods=["POST"])
def api_add_to_list():
    owner = current_username()
    if not owner:
        return json_error("Please login", 401)
    data = request.get_json(silent=True) or {}
    other = str(data.get("username", "")).strip()
    list_name = str(data.get("list_name", "")).strip()
    if not other or other == owner or not get_user(other):
        return json_error("Invalid user", 400)
    if not list_name or len(list_name) > 50:
        return json_error("List name must be 1-50 characters", 400)
    db = get_db()
    try:
        db.execute("""
            INSERT INTO chat_lists(owner,list_name,other_user)
            VALUES(?,?,?)
            ON CONFLICT(owner,list_name,other_user) DO NOTHING
        """, (owner, list_name, other))
        db.commit()
        return jsonify({"success": True})
    finally:
        db.close()


@app.route("/api/lists")
def api_lists():
    owner = current_username()
    if not owner:
        return json_error("Please login", 401)
    db = get_db()
    try:
        rows = db.execute("""
            SELECT list_name,other_user FROM chat_lists
            WHERE owner=? ORDER BY list_name
        """, (owner,)).fetchall()
        return jsonify({"lists": [
            {"list_name": row["list_name"], "username": row["other_user"]}
            for row in rows
        ]})
    finally:
        db.close()


# -------------------------
# DELETE OWN MESSAGE FOR ME
# -------------------------
@app.route("/api/messages/delete", methods=["POST"])
def api_delete_message():
    owner = current_username()
    if not owner:
        return json_error("Please login", 401)
    data = request.get_json(silent=True) or {}
    try:
        message_id = int(data.get("message_id"))
    except (TypeError, ValueError):
        return json_error("Invalid message ID", 400)
    db = get_db()
    try:
        message = db.execute(
            "SELECT id,sender FROM messages WHERE id=?", (message_id,)
        ).fetchone()
        if not message:
            return json_error("Message not found", 404)
        if message["sender"] != owner:
            return json_error("You can only delete your own messages", 403)
        db.execute("""
            INSERT INTO deleted_messages(owner,message_id)
            VALUES(?,?) ON CONFLICT(owner,message_id) DO NOTHING
        """, (owner, message_id))
        db.commit()
        return jsonify({"success": True})
    finally:
        db.close()


# -------------------------
# LOGOUT
# -------------------------
@app.route("/logout")
def logout():
    username = session.get("username")
    if username and active_sessions.get(username):
        active_sessions.pop(username, None)
    session.clear()
    return redirect(url_for("login"))


# -------------------------
# SOCKET.IO
# -------------------------
@socketio.on("connect")
def socket_connect():
    username = current_username()
    if not username:
        return False
    active_sessions[username] = request.sid
    join_room("user:" + username)


@socketio.on("disconnect")
def socket_disconnect():
    username = session.get("username")
    if username and active_sessions.get(username) == request.sid:
        active_sessions.pop(username, None)


@socketio.on("join_chat")
def socket_join_chat(data):
    owner = current_username()
    if not owner:
        return
    data = data or {}
    other = str(data.get("username", "")).strip()
    if not other or other == owner or not get_user(other):
        return
    db = get_db()
    try:
        if blocked_either_way(db, owner, other):
            return
    finally:
        db.close()
    join_room(chat_room_name(owner, other))


@socketio.on("send_message")
def socket_send_message(data):
    owner = current_username()
    if not owner:
        return
    data = data or {}
    other = str(data.get("username", "")).strip()
    message = str(data.get("message", "")).strip()
    if not other or other == owner or not message or len(message) > 5000:
        emit("message_error", {"error": "Invalid message"})
        return
    if not get_user(other):
        emit("message_error", {"error": "User not found"})
        return

    db = get_db()
    try:
        if blocked_either_way(db, owner, other):
            emit("message_error", {"error": "এই user-এর সাথে chat করা যাচ্ছে না"})
            return
        db.execute("""
            INSERT INTO messages(sender,receiver,message,created_at)
            VALUES(?,?,?,CURRENT_TIMESTAMP)
        """, (owner, other, message))
        ensure_preference(db, owner, other)
        ensure_preference(db, other, owner)
        db.execute("""
            UPDATE chat_preferences SET unread=1
            WHERE owner=? AND other_user=?
        """, (other, owner))
        db.execute("""
            UPDATE chat_preferences SET unread=0
            WHERE owner=? AND other_user=?
        """, (owner, other))
        db.commit()
    except Exception:
        db.con.rollback()
        app.logger.exception("Could not save message")
        emit("message_error", {"error": "Message could not be saved"})
        return
    finally:
        db.close()

    socketio.emit("new_message", {"username": other}, room="user:" + owner)
    socketio.emit("new_message", {"username": owner}, room="user:" + other)


# -------------------------
# ERROR HANDLERS
# -------------------------
@app.errorhandler(413)
def file_too_large(_error):
    return "Profile image is too large. Maximum size is 3 MB.", 413


@app.errorhandler(500)
def internal_error(_error):
    app.logger.exception("Internal server error")
    return "Server error. Please try again later.", 500


# -------------------------
# START SERVER
# -------------------------
if __name__ == "__main__":
    socketio.run(
        app,
        host="0.0.0.0",
        port=int(os.environ.get("PORT", 5000)),
        debug=False,
        allow_unsafe_werkzeug=True
    )
