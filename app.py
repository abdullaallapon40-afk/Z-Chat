from flask import Flask, request, redirect, session, render_template_string, jsonify, url_for
from flask_socketio import SocketIO, emit, join_room
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.utils import secure_filename
from datetime import timedelta
import os, uuid, sqlite3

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
FAVICON = '<link rel="icon" type="image/jpeg" href="/static/logo.jpg">' \
    '<link rel="apple-touch-icon" href="/static/logo.jpg">' \
    '<meta name="theme-color" content="#075e54">' \
    '<link rel="manifest" href="/manifest.webmanifest">'

if USE_POSTGRES:
    import psycopg2
    import psycopg2.extras


class DB:
    def __init__(self):
        if USE_POSTGRES:
            url = DATABASE_URL.replace("postgres://", "postgresql://", 1)
            self.con = psycopg2.connect(url, cursor_factory=psycopg2.extras.RealDictCursor)
        else:
            self.con = sqlite3.connect(os.environ.get("DB_PATH", "zchat.db"), timeout=30)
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
    if USE_POSTGRES:
        statements = [
            """CREATE TABLE IF NOT EXISTS users(
                id BIGSERIAL PRIMARY KEY, username TEXT UNIQUE NOT NULL,
                password TEXT NOT NULL, display_name TEXT, bio TEXT, photo TEXT)""",
            """CREATE TABLE IF NOT EXISTS messages(
                id BIGSERIAL PRIMARY KEY, sender TEXT NOT NULL, receiver TEXT NOT NULL,
                message TEXT NOT NULL, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)""",
            """CREATE TABLE IF NOT EXISTS chat_preferences(
                owner TEXT NOT NULL, other_user TEXT NOT NULL,
                blocked INTEGER NOT NULL DEFAULT 0, archived INTEGER NOT NULL DEFAULT 0,
                hidden INTEGER NOT NULL DEFAULT 0, pinned INTEGER NOT NULL DEFAULT 0,
                muted INTEGER NOT NULL DEFAULT 0, favorite INTEGER NOT NULL DEFAULT 0,
                unread INTEGER NOT NULL DEFAULT 0, clear_before_id BIGINT NOT NULL DEFAULT 0,
                PRIMARY KEY(owner,other_user))""",
            """CREATE TABLE IF NOT EXISTS chat_lists(
                id BIGSERIAL PRIMARY KEY, owner TEXT NOT NULL, list_name TEXT NOT NULL,
                other_user TEXT NOT NULL, UNIQUE(owner,list_name,other_user))""",
            """CREATE TABLE IF NOT EXISTS user_reports(
                id BIGSERIAL PRIMARY KEY, reporter TEXT NOT NULL, reported_user TEXT NOT NULL,
                reason TEXT NOT NULL, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)""",
            """CREATE TABLE IF NOT EXISTS deleted_messages(
                owner TEXT NOT NULL, message_id BIGINT NOT NULL, PRIMARY KEY(owner,message_id))"""
        ]
        for sql in statements:
            db.execute(sql)
        for col, typ in (("pinned","INTEGER"),("muted","INTEGER"),("favorite","INTEGER"),
                         ("unread","INTEGER"),("clear_before_id","BIGINT")):
            db.execute(f"ALTER TABLE chat_preferences ADD COLUMN IF NOT EXISTS {col} {typ} NOT NULL DEFAULT 0")
    else:
        statements = [
            """CREATE TABLE IF NOT EXISTS users(
                id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT UNIQUE NOT NULL,
                password TEXT NOT NULL, display_name TEXT, bio TEXT, photo TEXT)""",
            """CREATE TABLE IF NOT EXISTS messages(
                id INTEGER PRIMARY KEY AUTOINCREMENT, sender TEXT NOT NULL, receiver TEXT NOT NULL,
                message TEXT NOT NULL, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)""",
            """CREATE TABLE IF NOT EXISTS chat_preferences(
                owner TEXT NOT NULL, other_user TEXT NOT NULL,
                blocked INTEGER NOT NULL DEFAULT 0, archived INTEGER NOT NULL DEFAULT 0,
                hidden INTEGER NOT NULL DEFAULT 0, pinned INTEGER NOT NULL DEFAULT 0,
                muted INTEGER NOT NULL DEFAULT 0, favorite INTEGER NOT NULL DEFAULT 0,
                unread INTEGER NOT NULL DEFAULT 0, clear_before_id INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY(owner,other_user))""",
            """CREATE TABLE IF NOT EXISTS chat_lists(
                id INTEGER PRIMARY KEY AUTOINCREMENT, owner TEXT NOT NULL, list_name TEXT NOT NULL,
                other_user TEXT NOT NULL, UNIQUE(owner,list_name,other_user))""",
            """CREATE TABLE IF NOT EXISTS user_reports(
                id INTEGER PRIMARY KEY AUTOINCREMENT, reporter TEXT NOT NULL, reported_user TEXT NOT NULL,
                reason TEXT NOT NULL, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)""",
            """CREATE TABLE IF NOT EXISTS deleted_messages(
                owner TEXT NOT NULL, message_id INTEGER NOT NULL, PRIMARY KEY(owner,message_id))"""
        ]
        for sql in statements:
            db.execute(sql)
        columns = {r["name"] for r in db.execute("PRAGMA table_info(chat_preferences)").fetchall()}
        for col, typ in (("pinned","INTEGER"),("muted","INTEGER"),("favorite","INTEGER"),
                         ("unread","INTEGER"),("clear_before_id","INTEGER")):
            if col not in columns:
                db.execute(f"ALTER TABLE chat_preferences ADD COLUMN {col} {typ} NOT NULL DEFAULT 0")
    db.execute("UPDATE users SET display_name=username WHERE display_name IS NULL OR display_name=''")
    db.commit()
    db.close()


init_db()


def get_user(username):
    if not username:
        return None
    db = get_db()
    try:
        return db.execute("SELECT * FROM users WHERE username=?", (username,)).fetchone()
    finally:
        db.close()


def photo_url(user_or_photo):
    if not user_or_photo:
        return url_for("static", filename="logo.jpg")
    try:
        saved = user_or_photo["photo"]
    except (TypeError, KeyError, IndexError):
        saved = user_or_photo
    if not saved:
        return url_for("static", filename="logo.jpg")
    if str(saved).startswith(("https://", "http://")):
        return str(saved)
    return url_for("static", filename="uploads/" + str(saved))


def current_username():
    username = session.get("username")
    return username if get_user(username) else None


def ensure_preference(db, owner, other):
    if USE_POSTGRES:
        db.execute("""INSERT INTO chat_preferences(owner,other_user) VALUES(?,?)
                      ON CONFLICT(owner,other_user) DO NOTHING""", (owner, other))
    else:
        db.execute("""INSERT OR IGNORE INTO chat_preferences(owner,other_user) VALUES(?,?)""",
                   (owner, other))


def get_preference(db, owner, other):
    ensure_preference(db, owner, other)
    row = db.execute("SELECT * FROM chat_preferences WHERE owner=? AND other_user=?",
                     (owner, other)).fetchone()
    return dict(row) if row else {}


def blocked_either_way(db, a, b):
    return bool(db.execute("""SELECT 1 FROM chat_preferences WHERE blocked=1 AND
        ((owner=? AND other_user=?) OR (owner=? AND other_user=?)) LIMIT 1""",
        (a, b, b, a)).fetchone())


def chat_room_name(a, b):
    return "chat:" + ":".join(sorted([a, b]))


LOGIN = """<!doctype html><html><head><title>Z Chat - Login</title>""" + FAVICON + """
<meta name="viewport" content="width=device-width,initial-scale=1"><style>
*{box-sizing:border-box}body{margin:0;min-height:100vh;display:grid;place-items:center;background:linear-gradient(135deg,#09051b,#17103c);font-family:Arial;color:white;padding:20px}
.card{width:100%;max-width:400px;padding:32px 26px;background:#ffffff10;border:1px solid #ffffff20;border-radius:22px;text-align:center}
.logo{width:105px;height:105px;object-fit:contain;border-radius:18px}h1{color:#a78bfa}p{color:#bbb}
input{width:100%;padding:14px;margin:9px 0;border:1px solid #555;border-radius:10px;background:#ffffff12;color:white;font-size:16px}
button{padding:12px 16px;border:0;border-radius:10px;background:linear-gradient(90deg,#8b5cf6,#06b6d4);color:white;font-weight:bold;cursor:pointer}
.primary{width:100%;margin-top:12px;font-size:16px}a{color:#67e8f9;text-decoration:none}.error{color:#fb7185}
</style></head><body><div class="card"><img src="/static/logo.jpg" class="logo" onerror="this.style.display='none'">
<h1>Z CHAT</h1><p>Welcome back! Login to continue.</p>{% if error %}<p class="error">{{error}}</p>{% endif %}
<form method="POST"><input name="username" placeholder="Username" required>
<input name="password" type="password" placeholder="Password" required><button class="primary">LOGIN</button></form>
<p>Don't have an account? <a href="/register">Create Account</a></p></div></body></html>"""

REGISTER = """<!doctype html><html><head><title>Z Chat - Register</title>""" + FAVICON + """
<meta name="viewport" content="width=device-width,initial-scale=1"><style>
*{box-sizing:border-box}body{margin:0;min-height:100vh;display:grid;place-items:center;background:linear-gradient(135deg,#09051b,#17103c);font-family:Arial;color:white;padding:20px}
.card{width:100%;max-width:400px;padding:32px 26px;background:#ffffff10;border:1px solid #ffffff20;border-radius:22px;text-align:center}
.logo{width:105px;height:105px;object-fit:contain;border-radius:18px}h1{color:#a78bfa}p{color:#bbb}
input{width:100%;padding:14px;margin:9px 0;border:1px solid #555;border-radius:10px;background:#ffffff12;color:white;font-size:16px}
button{width:100%;padding:14px;margin-top:12px;border:0;border-radius:10px;background:linear-gradient(90deg,#8b5cf6,#06b6d4);color:white;font-weight:bold;cursor:pointer}
a{color:#67e8f9;text-decoration:none}.error{color:#fb7185}
</style></head><body><div class="card"><img src="/static/logo.jpg" class="logo" onerror="this.style.display='none'">
<h1>CREATE ACCOUNT</h1><p>Join Z Chat today</p>{% if error %}<p class="error">{{error}}</p>{% endif %}
<form method="POST"><input name="username" placeholder="Choose Username" required>
<input name="password" type="password" placeholder="Choose Password" required><button>REGISTER</button></form>
<p>Already have an account? <a href="/login">Login</a></p></div></body></html>"""

PROFILE = """<!doctype html><html><head><title>My Profile - Z Chat</title>""" + FAVICON + """
<meta name="viewport" content="width=device-width,initial-scale=1"><style>
*{box-sizing:border-box}body{margin:0;min-height:100vh;padding:20px;background:linear-gradient(135deg,#09051b,#17103c);color:white;font-family:Arial}
.card{max-width:480px;margin:35px auto;padding:28px;background:#ffffff10;border:1px solid #ffffff25;border-radius:22px;text-align:center}
.logo{width:55px;height:55px;object-fit:contain}.avatar{width:125px;height:125px;border-radius:50%;object-fit:cover;border:3px solid #9b7bff;margin:15px}
input,textarea{width:100%;padding:13px;margin:9px 0;border:1px solid #555;border-radius:10px;background:#ffffff12;color:white;font-size:15px}
textarea{height:100px}button{width:100%;padding:14px;margin-top:12px;border:0;border-radius:10px;background:linear-gradient(90deg,#8b5cf6,#06b6d4);color:white;font-weight:bold;cursor:pointer}
a{color:#67e8f9;text-decoration:none}.small{color:#aaa;font-size:13px}.error{color:#fb7185}.success{color:#4ade80}.share{background:linear-gradient(90deg,#059669,#06b6d4)}
</style></head><body><div class="card"><img src="/static/logo.jpg" class="logo"><h2>MY PROFILE</h2>
<img src="{{photo}}" class="avatar"><p>@{{user.username}}</p>
{% if error %}<p class="error">{{error}}</p>{% endif %}{% if success %}<p class="success">{{success}}</p>{% endif %}
<form method="POST" enctype="multipart/form-data"><label>Display Name</label>
<input name="display_name" value="{{user.display_name or user.username}}" maxlength="40" required>
<label>Profile Picture</label><input type="file" name="photo" accept="image/png,image/jpeg,image/gif,image/webp">
<p class="small">Maximum 3 MB.</p><label>Bio</label><textarea name="bio" maxlength="250">{{user.bio or ''}}</textarea>
<button>SAVE PROFILE</button></form><button class="share" type="button" onclick="shareProfile()">SHARE PROFILE</button>
<p class="small" id="shareStatus"></p><p><a href="{{public_path}}" target="_blank">View Public Profile</a></p>
<p><a href="/chat">← Back to Chat</a></p></div><script>
async function shareProfile(){const link=window.location.origin+{{public_path|tojson}};const s=document.getElementById('shareStatus');
try{if(navigator.share)await navigator.share({title:'Z Chat Profile',url:link});
else if(navigator.clipboard&&window.isSecureContext){await navigator.clipboard.writeText(link);s.textContent='Profile link copied!';}
else window.prompt('Copy your profile link:',link);}catch(e){if(e.name!=='AbortError')s.textContent='Could not share profile.';}}
</script></body></html>"""

PUBLIC_PROFILE = """<!doctype html><html><head><title>{{user.display_name or user.username}} - Z Chat</title>""" + FAVICON + """
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta property="og:title" content="{{user.display_name or user.username}} - Z Chat">
<meta property="og:description" content="{{user.bio or 'Connect with me on Z Chat.'}}">
<meta property="og:image" content="{{absolute_photo}}">
<style>*{box-sizing:border-box}body{margin:0;min-height:100vh;padding:20px;background:linear-gradient(135deg,#09051b,#17103c);color:white;font-family:Arial;display:grid;place-items:center}
.card{width:100%;max-width:430px;padding:30px;background:#ffffff10;border:1px solid #ffffff25;border-radius:22px;text-align:center}
.logo{width:55px;height:55px;object-fit:contain}.avatar{width:135px;height:135px;border-radius:50%;object-fit:cover;border:3px solid #9b7bff;margin:18px}
h1{color:#c4b5fd}.bio{color:#ddd;white-space:pre-wrap;overflow-wrap:anywhere;line-height:1.5}
button{width:100%;padding:14px;margin-top:12px;border:0;border-radius:10px;background:linear-gradient(90deg,#8b5cf6,#06b6d4);color:white;font-weight:bold;cursor:pointer}
a{color:#67e8f9;text-decoration:none}.small{color:#aaa;font-size:13px}</style></head><body><main class="card">
<img src="/static/logo.jpg" class="logo"><h1>Z CHAT</h1><img src="{{photo}}" class="avatar">
<h2>{{user.display_name or user.username}}</h2><p class="small">@{{user.username}}</p><p class="bio">{{user.bio or 'No bio yet.'}}</p>
<button onclick="sharePublicProfile()">SHARE PROFILE</button><p id="status" class="small"></p><p><a href="/register">Join Z Chat</a></p>
</main><script>async function sharePublicProfile(){const link=window.location.href;const s=document.getElementById('status');
try{if(navigator.share)await navigator.share({title:document.title,url:link});
else if(navigator.clipboard&&window.isSecureContext){await navigator.clipboard.writeText(link);s.textContent='Profile link copied!';}
else window.prompt('Copy profile link:',link);}catch(e){if(e.name!=='AbortError')s.textContent='Unable to share this link.';}}</script></body></html>"""

CHAT = r"""<!doctype html><html lang="en"><head><meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Z Chat</title>""" + FAVICON + """
<script src="https://cdn.socket.io/4.8.1/socket.io.min.js"></script><style>
*{box-sizing:border-box}body{margin:0;background:#eef2f7;font-family:Arial,sans-serif;color:#172033}
header{height:60px;background:#075e54;color:white;display:flex;align-items:center;justify-content:space-between;padding:0 16px}
header a{color:white;text-decoration:none;margin-left:14px;font-size:14px}
.brand{display:flex;align-items:center;gap:9px}.brand img{width:35px;height:35px;object-fit:contain;border-radius:8px;background:#fff}
.app{height:calc(100vh - 60px);display:grid;grid-template-columns:300px 1fr;max-width:1200px;margin:auto;background:white}
.sidebar{border-right:1px solid #ddd;overflow-y:auto}.side-title{padding:16px;font-weight:bold;border-bottom:1px solid #eee}
.tabs{display:flex;gap:6px;padding:10px}.tabs button{flex:1;border:0;padding:9px;border-radius:8px;background:#eee;cursor:pointer}
.tabs button.active{background:#075e54;color:white}.user{display:flex;align-items:center;gap:10px;padding:12px;border-bottom:1px solid #f0f0f0;cursor:pointer;position:relative}
.user:hover{background:#f4f8f7}.avatar{width:42px;height:42px;border-radius:50%;object-fit:cover;background:#ddd;flex-shrink:0}
.user-info{flex:1;min-width:0}.user-info strong{display:block;overflow:hidden;text-overflow:ellipsis}
.user-info small{color:#777}.menu-btn{border:0;background:transparent;font-size:22px;cursor:pointer}
.user-menu{position:absolute;right:8px;top:42px;background:white;box-shadow:0 3px 15px #0003;border-radius:9px;z-index:20;min-width:205px;padding:5px}
.user-menu button{display:block;width:100%;text-align:left;padding:10px;border:0;background:white;cursor:pointer;border-radius:5px}
.user-menu button:hover{background:#eee}.chat{display:flex;flex-direction:column;min-width:0}
.chat-head{height:65px;padding:10px 16px;border-bottom:1px solid #eee;display:flex;align-items:center;gap:10px}
.chat-head strong{flex:1}.messages{flex:1;overflow-y:auto;padding:18px;background:#e9eff2;display:flex;flex-direction:column;gap:9px}
.date-separator{align-self:center;background:#dce5e8;color:#43545a;padding:6px 13px;border-radius:9px;font-size:12px;margin:8px 0;box-shadow:0 1px 2px #0001}\n.msg{max-width:78%;padding:10px 12px;border-radius:12px;background:white;overflow-wrap:anywhere;position:relative}
.msg.mine{align-self:flex-end;background:#d9fdd3}.msg small{display:block;color:#777;font-size:10px;margin-top:5px}
.msg button{border:0;background:transparent;color:#777;cursor:pointer;font-size:11px;margin-left:8px}
.send{display:flex;padding:12px;gap:8px;border-top:1px solid #eee}.send input{flex:1;min-width:0;padding:13px;border:1px solid #ddd;border-radius:22px;outline:none}
.send button{background:#075e54;color:white;border:0;border-radius:22px;padding:0 22px;cursor:pointer}
.empty{margin:auto;color:#888;text-align:center;padding:20px}.status{font-size:12px;color:#777}
@media(max-width:650px){.app{grid-template-columns:115px 1fr}.side-title{padding:12px 5px;font-size:14px}
.tabs{padding:5px;flex-direction:column}.tabs button{padding:7px;font-size:11px}.user{padding:9px 5px;gap:4px;flex-wrap:wrap}
.avatar{width:30px;height:30px}.user-info{font-size:11px}.user-info small{font-size:9px}
.menu-btn{font-size:18px}.msg{max-width:90%}header{padding:0 9px}header a{margin-left:7px;font-size:12px}}
</style></head><body><header><strong class="brand"><img src="/static/logo.jpg" alt="Z Chat Logo" onerror="this.style.display='none'"> Z Chat</strong>
<div><a href="/profile">Profile</a><a href="/logout">Logout</a></div></header>
<div class="app"><aside class="sidebar"><div class="side-title">Chats</div><div class="tabs">
<button class="active" onclick="showTab('active',this)">Chats</button><button onclick="showTab('archived',this)">Archive</button></div>
<div id="userList"></div></aside><main class="chat"><div class="chat-head">
<img id="chatAvatar" class="avatar" src="/static/logo.jpg"><strong id="chatTitle">Select a chat</strong><span id="chatStatus" class="status"></span></div>
<div id="messages" class="messages"><div class="empty">কথা শুরু করতে একজন user নির্বাচন করো</div></div>
<form class="send" onsubmit="sendMessage(event)"><input id="messageInput" placeholder="Write a message..." autocomplete="off">
<button type="submit">Send</button></form></main></div>
<script>
const socket=io();let currentChat=null,currentTab='active',usersCache=[],lastMessageId=0;
async function api(url,data=null){const opt=data?{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(data)}:{};
const r=await fetch(url,opt);let j={};try{j=await r.json()}catch(e){}if(!r.ok||j.error)throw Error(j.error||'Request failed');return j;}
function esc(v){return String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));}
async function showTab(tab,btn){currentTab=tab;document.querySelectorAll('.tabs button').forEach(x=>x.classList.remove('active'));if(btn)btn.classList.add('active');await loadChats();}
async function loadChats(){const list=document.getElementById('userList');try{const d=await api('/api/chats?tab='+encodeURIComponent(currentTab));usersCache=d.users||[];list.innerHTML='';
if(!usersCache.length){list.innerHTML='<div class="empty">No chats found</div>';return;}
usersCache.forEach(u=>{const item=document.createElement('div');item.className='user';const photo=u.photo||'/static/logo.jpg';
const flags=[u.pinned?'📌':'',u.favorite?'⭐':'',u.unread?'🔵':'',u.muted?'🔕':''].filter(Boolean).join(' ');
item.innerHTML=`<img class="avatar" src="${esc(photo)}" onerror="this.src='/static/logo.jpg'">
<div class="user-info"><strong>${esc(u.display_name||u.username)}</strong><small>${esc(flags||u.username)}</small></div>
<button class="menu-btn" type="button">⋮</button>`;
item.querySelector('.user-info').addEventListener('click',()=>openChat(u.username,u.display_name||u.username,photo));
item.querySelector('.menu-btn').addEventListener('click',e=>{e.stopPropagation();showUserMenu(e,u,item)});list.appendChild(item);});
}catch(e){list.innerHTML='<div class="empty">'+esc(e.message)+'</div>';}}
function showUserMenu(ev,u,el){document.querySelectorAll('.user-menu').forEach(m=>m.remove());const menu=document.createElement('div');menu.className='user-menu';
const entries=[[u.archived?'Restore Chat':'Archive Chat','archive'],[u.muted?'Unmute Notifications':'Mute Notifications','mute'],
[u.pinned?'Unpin Chat':'Pin Chat','pin'],['Mark as Unread','unread'],[u.favorite?'Remove Favourite':'Add to Favourites','favorite'],
['Add to List','list'],[u.blocked?'Unblock User':'Block User','block'],['Clear Chat for Me','clear']];
entries.forEach(([label,action])=>{const b=document.createElement('button');b.textContent=label;b.onclick=async e=>{e.stopPropagation();menu.remove();await runUserMenuAction(action,u.username)};menu.appendChild(b)});el.appendChild(menu);}
async function runUserMenuAction(action,username){try{if(action==='list'){const n=prompt('List name লিখো:');if(!n||!n.trim())return;await api('/api/lists/add',{username,list_name:n.trim()});}
else await api('/api/action',{action,username});await loadChats();}catch(e){alert(e.message)}}
async function openChat(username,name,photo){currentChat=username;lastMessageId=0;document.getElementById('chatTitle').textContent=name||username;
const av=document.getElementById('chatAvatar');av.src=photo||'/static/logo.jpg';av.style.display='block';
document.getElementById('messages').innerHTML='<div class="empty">Loading messages...</div>';
try{const d=await api('/api/state/'+encodeURIComponent(username));document.getElementById('chatStatus').textContent=d.online?'Online':'Offline';
socket.emit('join_chat',{username});await loadMessages();await api('/api/action',{action:'read',username});loadChats();}
catch(e){document.getElementById('messages').innerHTML='<div class="empty">'+esc(e.message)+'</div>';}}
function messageDateInfo(raw){
 const value=String(raw||'').trim();
 if(!value)return null;
 // Database timestamps without a timezone are stored as UTC.
 const normalized=/[zZ]|[+-]\\d\\d:?\\d\\d$/.test(value)?value:value.replace(' ','T')+'Z';
 const date=new Date(normalized);
 if(Number.isNaN(date.getTime()))return null;
 const parts=new Intl.DateTimeFormat('en-CA',{timeZone:'Asia/Dhaka',year:'numeric',month:'2-digit',day:'2-digit'}).formatToParts(date);
 const part=k=>parts.find(x=>x.type===k)?.value||'';
 const key=part('year')+'-'+part('month')+'-'+part('day');
 const todayParts=new Intl.DateTimeFormat('en-CA',{timeZone:'Asia/Dhaka',year:'numeric',month:'2-digit',day:'2-digit'}).formatToParts(new Date());
 const today=todayParts.find(x=>x.type==='year').value+'-'+todayParts.find(x=>x.type==='month').value+'-'+todayParts.find(x=>x.type==='day').value;
 const yesterdayDate=new Date(Date.now()-86400000);
 const yp=new Intl.DateTimeFormat('en-CA',{timeZone:'Asia/Dhaka',year:'numeric',month:'2-digit',day:'2-digit'}).formatToParts(yesterdayDate);
 const yesterday=yp.find(x=>x.type==='year').value+'-'+yp.find(x=>x.type==='month').value+'-'+yp.find(x=>x.type==='day').value;
 let label;
 if(key===today)label='Today';
 else if(key===yesterday)label='Yesterday';
 else label=new Intl.DateTimeFormat('en-GB',{timeZone:'Asia/Dhaka',weekday:'long',day:'2-digit',month:'short',year:'numeric'}).format(date);
 const time=new Intl.DateTimeFormat('en-US',{timeZone:'Asia/Dhaka',hour:'2-digit',minute:'2-digit',hour12:true}).format(date);
 return {key,label,time};
}
let lastDisplayedDateKey=null;
async function loadMessages(){if(!currentChat)return;try{const d=await api('/api/messages/'+encodeURIComponent(currentChat));const box=document.getElementById('messages');box.innerHTML='';lastMessageId=0;lastDisplayedDateKey=null;
(d.messages||[]).forEach(m=>{appendMessage(m);});box.scrollTop=box.scrollHeight;}catch(e){document.getElementById('messages').innerHTML='<div class="empty">'+esc(e.message)+'</div>';}}
function appendMessage(m){if(!m||!m.id||Number(m.id)<=lastMessageId)return;const box=document.getElementById('messages');const empty=box.querySelector('.empty');if(empty)empty.remove();
lastMessageId=Math.max(lastMessageId,Number(m.id));const mine=!!m.mine;const div=document.createElement('div');div.className='msg'+(mine?' mine':'');div.dataset.id=m.id;
const dateInfo=messageDateInfo(m.created_at);
if(dateInfo&&dateInfo.key!==lastDisplayedDateKey){const separator=document.createElement('div');separator.className='date-separator';separator.textContent=dateInfo.label;box.appendChild(separator);lastDisplayedDateKey=dateInfo.key;}
const timeText=dateInfo?dateInfo.time:'';
div.innerHTML=`<span>${esc(m.message)}</span><small>${esc(timeText)}${mine?' <button type="button" class="delete-message">Delete for me</button>':''}</small>`;
const del=div.querySelector('.delete-message');if(del)del.onclick=async()=>{if(!confirm('এই মেসেজটি শুধু তোমার chat থেকে মুছবে?'))return;try{await api('/api/messages/delete',{message_id:m.id});div.remove()}catch(e){alert(e.message)}};
box.appendChild(div);box.scrollTop=box.scrollHeight;}
function sendMessage(e){e.preventDefault();const input=document.getElementById('messageInput'),message=input.value.trim();if(!currentChat||!message)return;
socket.emit('send_message',{username:currentChat,message});input.value='';}
socket.on('new_message',d=>{if(d&&d.username===currentChat&&d.message)appendMessage(d.message);loadChats();});
socket.on('message_error',d=>alert(d.error||'Message could not be sent.'));
socket.on('connect',()=>{if(currentChat)socket.emit('join_chat',{username:currentChat});});
document.addEventListener('click',e=>{if(!e.target.closest('.user-menu')&&!e.target.closest('.menu-btn'))document.querySelectorAll('.user-menu').forEach(m=>m.remove())});
loadChats();
</script></body></html>"""


@app.route("/manifest.webmanifest")
def web_manifest():
    return jsonify({
        "name": "Z Chat",
        "short_name": "Z Chat",
        "start_url": "/chat",
        "display": "standalone",
        "background_color": "#075e54",
        "theme_color": "#075e54",
        "icons": [{
            "src": "/static/logo.jpg",
            "sizes": "any",
            "type": "image/jpeg",
            "purpose": "any"
        }]
    })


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
                db.execute("INSERT INTO users(username,password,display_name) VALUES(?,?,?)",
                           (username, generate_password_hash(password), username))
                db.commit()
                return redirect("/login")
            except Exception as exc:
                if (USE_POSTGRES and getattr(exc, "pgcode", None) == "23505") or (
                    not USE_POSTGRES and isinstance(exc, sqlite3.IntegrityError)):
                    error = "Username already exists."
                else:
                    raise
            finally:
                db.close()
    return render_template_string(REGISTER, error=error)


@app.route("/login", methods=["GET", "POST"])
def login():
    error = None
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        db = get_db()
        try:
            user = db.execute("SELECT * FROM users WHERE username=?", (username,)).fetchone()
        finally:
            db.close()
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
                        cloudinary.config(cloud_name=cloud_name, api_key=cloud_key,
                                          api_secret=cloud_secret, secure=True)
                        uploaded = cloudinary.uploader.upload(
                            photo, folder="z-chat/profile-pictures",
                            public_id="user_" + secure_filename(username),
                            overwrite=True, resource_type="image")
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
                    db.execute("UPDATE users SET display_name=?,bio=?,photo=? WHERE username=?",
                               (name, bio, new_photo, username))
                else:
                    db.execute("UPDATE users SET display_name=?,bio=? WHERE username=?",
                               (name, bio, username))
                db.commit()
            finally:
                db.close()
            success = "Profile updated successfully!"
            user = get_user(username)
    public_path = url_for("public_profile", username=username)
    return render_template_string(PROFILE, user=user, photo=photo_url(user),
                                  public_path=public_path, error=error, success=success)


@app.route("/u/<username>")
def public_profile(username):
    user = get_user(username)
    if not user:
        return "Profile not found.", 404
    photo = photo_url(user)
    absolute_photo = request.url_root.rstrip("/") + photo
    return render_template_string(PUBLIC_PROFILE, user=user, photo=photo, absolute_photo=absolute_photo)


@app.route("/chat")
def chat_page():
    if not current_username():
        return redirect(url_for("login"))
    return render_template_string(CHAT)


@app.route("/api/chats")
def api_chats():
    owner = current_username()
    if not owner:
        return jsonify({"error": "Please login"}), 401
    tab = request.args.get("tab", "active")
    db = get_db()
    try:
        rows = db.execute("SELECT username,display_name,photo FROM users WHERE username!=? ORDER BY display_name",
                          (owner,)).fetchall()
        users = []
        for row in rows:
            other = row["username"]
            p = get_preference(db, owner, other)
            archived, hidden = bool(p.get("archived", 0)), bool(p.get("hidden", 0))
            if (tab == "archived" and not archived) or (tab != "archived" and (archived or hidden)):
                continue
            users.append({"username": other, "display_name": row["display_name"] or other,
                "photo": photo_url(row["photo"]), "archived": archived, "hidden": hidden,
                "blocked": bool(p.get("blocked", 0)), "pinned": bool(p.get("pinned", 0)),
                "muted": bool(p.get("muted", 0)), "favorite": bool(p.get("favorite", 0)),
                "unread": bool(p.get("unread", 0))})
        users.sort(key=lambda x: (not x["pinned"], not x["favorite"], x["display_name"].lower()))
        return jsonify({"users": users})
    finally:
        db.close()


@app.route("/api/state/<username>")
def api_user_state(username):
    if not current_username():
        return jsonify({"error": "Please login"}), 401
    if not get_user(username):
        return jsonify({"error": "User not found"}), 404
    return jsonify({"username": username, "online": username in active_sessions})


@app.route("/api/messages/<username>")
def api_messages(username):
    owner = current_username()
    if not owner:
        return jsonify({"error": "Please login"}), 401
    if not get_user(username):
        return jsonify({"error": "User not found"}), 404
    db = get_db()
    try:
        if blocked_either_way(db, owner, username):
            return jsonify({"error": "এই user-এর সাথে chat করা যাচ্ছে না"}), 403
        p = get_preference(db, owner, username)
        clear_id = p.get("clear_before_id") or 0
        rows = db.execute("""SELECT m.id,m.sender,m.receiver,m.message,m.created_at FROM messages m
            WHERE ((m.sender=? AND m.receiver=?) OR (m.sender=? AND m.receiver=?)) AND m.id>?
            AND NOT EXISTS(SELECT 1 FROM deleted_messages d WHERE d.owner=? AND d.message_id=m.id)
            ORDER BY m.id ASC""", (owner, username, username, owner, clear_id, owner)).fetchall()
        messages = [{"id": r["id"], "sender": r["sender"], "receiver": r["receiver"],
                     "message": r["message"], "created_at": str(r["created_at"] or ""),
                     "mine": r["sender"] == owner} for r in rows]
        return jsonify({"messages": messages})
    finally:
        db.close()


@app.route("/api/action", methods=["POST"])
def api_action():
    owner = current_username()
    if not owner:
        return jsonify({"error": "Please login"}), 401
    data = request.get_json(silent=True) or {}
    action, other = str(data.get("action", "")).strip(), str(data.get("username", "")).strip()
    if not other or other == owner or not get_user(other):
        return jsonify({"error": "Invalid user"}), 400
    db = get_db()
    try:
        ensure_preference(db, owner, other)
        fields = {"archive": "archived", "mute": "muted", "pin": "pinned",
                  "favorite": "favorite", "block": "blocked"}
        if action in fields:
            col = fields[action]
            row = get_preference(db, owner, other)
            value = 0 if bool(row.get(col, 0)) else 1
            db.execute(f"UPDATE chat_preferences SET {col}=? WHERE owner=? AND other_user=?",
                       (value, owner, other))
            db.commit()
            return jsonify({"success": True, "value": value})
        elif action in ("unread", "read"):
            db.execute("UPDATE chat_preferences SET unread=? WHERE owner=? AND other_user=?",
                       (1 if action == "unread" else 0, owner, other))
        elif action == "clear":
            row = db.execute("""SELECT COALESCE(MAX(id),0) AS last_id FROM messages
                WHERE (sender=? AND receiver=?) OR (sender=? AND receiver=?)""",
                (owner, other, other, owner)).fetchone()
            db.execute("UPDATE chat_preferences SET clear_before_id=? WHERE owner=? AND other_user=?",
                       (row["last_id"] or 0, owner, other))
        elif action == "hide":
            db.execute("UPDATE chat_preferences SET hidden=1 WHERE owner=? AND other_user=?", (owner, other))
        elif action == "restore":
            db.execute("UPDATE chat_preferences SET hidden=0,archived=0 WHERE owner=? AND other_user=?",
                       (owner, other))
        elif action == "report":
            db.execute("INSERT INTO user_reports(reporter,reported_user,reason) VALUES(?,?,?)",
                       (owner, other, str(data.get("reason", "Other"))[:500]))
        else:
            return jsonify({"error": "Unknown action"}), 400
        db.commit()
        return jsonify({"success": True})
    finally:
        db.close()


@app.route("/api/lists/add", methods=["POST"])
def api_add_to_list():
    owner = current_username()
    if not owner:
        return jsonify({"error": "Please login"}), 401
    data = request.get_json(silent=True) or {}
    other, list_name = str(data.get("username", "")).strip(), str(data.get("list_name", "")).strip()
    if not other or other == owner or not get_user(other):
        return jsonify({"error": "Invalid user"}), 400
    if not list_name or len(list_name) > 50:
        return jsonify({"error": "List name must be 1-50 characters"}), 400
    db = get_db()
    try:
        if USE_POSTGRES:
            db.execute("""INSERT INTO chat_lists(owner,list_name,other_user) VALUES(?,?,?)
                          ON CONFLICT(owner,list_name,other_user) DO NOTHING""", (owner,list_name,other))
        else:
            db.execute("""INSERT OR IGNORE INTO chat_lists(owner,list_name,other_user) VALUES(?,?,?)""",
                       (owner,list_name,other))
        db.commit()
        return jsonify({"success": True})
    finally:
        db.close()


@app.route("/api/lists")
def api_lists():
    owner = current_username()
    if not owner:
        return jsonify({"error": "Please login"}), 401
    db = get_db()
    try:
        rows = db.execute("SELECT list_name,other_user FROM chat_lists WHERE owner=? ORDER BY list_name",
                          (owner,)).fetchall()
        return jsonify({"lists": [{"list_name": r["list_name"], "username": r["other_user"]} for r in rows]})
    finally:
        db.close()


@app.route("/api/messages/delete", methods=["POST"])
def api_delete_message():
    owner = current_username()
    if not owner:
        return jsonify({"error": "Please login"}), 401
    data = request.get_json(silent=True) or {}
    try:
        message_id = int(data.get("message_id"))
    except (TypeError, ValueError):
        return jsonify({"error": "Invalid message ID"}), 400
    db = get_db()
    try:
        message = db.execute("SELECT id,sender FROM messages WHERE id=?", (message_id,)).fetchone()
        if not message:
            return jsonify({"error": "Message not found"}), 404
        if message["sender"] != owner:
            return jsonify({"error": "You can only delete your own messages"}), 403
        if USE_POSTGRES:
            db.execute("INSERT INTO deleted_messages(owner,message_id) VALUES(?,?) ON CONFLICT(owner,message_id) DO NOTHING",
                       (owner,message_id))
        else:
            db.execute("INSERT OR IGNORE INTO deleted_messages(owner,message_id) VALUES(?,?)", (owner,message_id))
        db.commit()
        return jsonify({"success": True})
    finally:
        db.close()


@app.route("/logout")
def logout():
    username = current_username()
    if username and active_sessions.get(username):
        active_sessions.pop(username, None)
    session.clear()
    return redirect(url_for("login"))


@socketio.on("connect")
def socket_connect():
    username = current_username()
    if not username:
        return False
    active_sessions[username] = request.sid
    join_room("user:" + username)


@socketio.on("disconnect")
def socket_disconnect():
    username = current_username()
    if username and active_sessions.get(username) == request.sid:
        active_sessions.pop(username, None)


@socketio.on("join_chat")
def socket_join_chat(data):
    owner = current_username()
    if not owner:
        return
    other = str((data or {}).get("username", "")).strip()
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
    if not other or other == owner or not message or len(message) > 5000 or not get_user(other):
        emit("message_error", {"error": "Invalid message or user"})
        return
    db = get_db()
    try:
        if blocked_either_way(db, owner, other):
            emit("message_error", {"error": "এই user-এর সাথে chat করা যাচ্ছে না"})
            return
        cur = db.execute("""INSERT INTO messages(sender,receiver,message,created_at)
                            VALUES(?,?,?,CURRENT_TIMESTAMP) RETURNING id,created_at""",
                         (owner, other, message))
        saved = cur.fetchone()
        ensure_preference(db, owner, other)
        ensure_preference(db, other, owner)
        db.execute("UPDATE chat_preferences SET unread=1 WHERE owner=? AND other_user=?", (other, owner))
        db.execute("UPDATE chat_preferences SET unread=0 WHERE owner=? AND other_user=?", (owner, other))
        db.commit()
        msg = {"id": saved["id"], "sender": owner, "receiver": other, "message": message,
               "created_at": str(saved["created_at"] or ""), "mine": True}
        recipient_msg = dict(msg)
        recipient_msg["mine"] = False
    finally:
        db.close()
    socketio.emit("new_message", {"username": other, "message": msg}, room="user:" + owner)
    socketio.emit("new_message", {"username": owner, "message": recipient_msg}, room="user:" + other)


if __name__ == "__main__":
    socketio.run(app, host="0.0.0.0", port=int(os.environ.get("PORT", 5000)),
                 debug=False, allow_unsafe_werkzeug=True)
