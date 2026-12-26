from flask import Flask, request, redirect, session, render_template_string, jsonify, url_for
from flask_socketio import SocketIO, emit, join_room
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.utils import secure_filename
from datetime import timedelta
from contextlib import contextmanager
import os, uuid, sqlite3

# PostgreSQL is used on Render when DATABASE_URL is set.
# SQLite is used locally when DATABASE_URL is not set.
DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()
USE_POSTGRES = bool(DATABASE_URL)

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "change-this-secret-key")
app.permanent_session_lifetime = timedelta(days=365)
app.config["MAX_CONTENT_LENGTH"] = 3 * 1024 * 1024

socketio = SocketIO(app, cors_allowed_origins="*", async_mode="threading")
UPLOAD_FOLDER = "static/uploads"
os.makedirs(UPLOAD_FOLDER, exist_ok=True)
active_sessions = {}
ALLOWED_EXTENSIONS = {"png", "jpg", "jpeg", "gif", "webp"}
FAVICON = '<link rel="icon" type="image/jpeg" href="/static/logo.jpg">'

if USE_POSTGRES:
    try:
        import psycopg2
        import psycopg2.extras
    except ImportError:
        raise RuntimeError("PostgreSQL driver missing. Add psycopg2-binary to requirements.txt")


class DB:
    """Small compatibility wrapper for SQLite and PostgreSQL."""
    def __init__(self):
        if USE_POSTGRES:
            url = DATABASE_URL.replace("postgres://", "postgresql://", 1)
            self.con = psycopg2.connect(url, cursor_factory=psycopg2.extras.RealDictCursor)
        else:
            self.con = sqlite3.connect(os.environ.get("DB_PATH", "zchat.db"), timeout=30)
            self.con.row_factory = sqlite3.Row

    def execute(self, sql, params=()):
        if USE_POSTGRES:
            sql = sql.replace("?", "%s")
            cur = self.con.cursor()
            cur.execute(sql, params)
            return cur
        return self.con.execute(sql, params)

    def commit(self):
        self.con.commit()

    def close(self):
        self.con.close()


def get_db():
    return DB()


def init_db():
    con = get_db()
    if USE_POSTGRES:
        con.execute("""CREATE TABLE IF NOT EXISTS users(
            id BIGSERIAL PRIMARY KEY,
            username TEXT UNIQUE NOT NULL,
            password TEXT NOT NULL,
            display_name TEXT,
            bio TEXT,
            photo TEXT
        )""")
        con.execute("""CREATE TABLE IF NOT EXISTS messages(
            id BIGSERIAL PRIMARY KEY,
            sender TEXT NOT NULL,
            receiver TEXT NOT NULL,
            message TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )""")
        con.execute("""CREATE TABLE IF NOT EXISTS chat_preferences(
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
        )""")
        con.execute("ALTER TABLE chat_preferences ADD COLUMN IF NOT EXISTS pinned INTEGER NOT NULL DEFAULT 0")
        con.execute("ALTER TABLE chat_preferences ADD COLUMN IF NOT EXISTS muted INTEGER NOT NULL DEFAULT 0")
        con.execute("ALTER TABLE chat_preferences ADD COLUMN IF NOT EXISTS favorite INTEGER NOT NULL DEFAULT 0")
        con.execute("ALTER TABLE chat_preferences ADD COLUMN IF NOT EXISTS unread INTEGER NOT NULL DEFAULT 0")
        con.execute("""CREATE TABLE IF NOT EXISTS chat_lists(
            id BIGSERIAL PRIMARY KEY, owner TEXT NOT NULL, list_name TEXT NOT NULL,
            other_user TEXT NOT NULL, UNIQUE(owner,list_name,other_user)
        )""")
        con.execute("""CREATE TABLE IF NOT EXISTS user_reports(
            id BIGSERIAL PRIMARY KEY, reporter TEXT NOT NULL, reported_user TEXT NOT NULL,
            reason TEXT NOT NULL, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )""")
        con.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS display_name TEXT")
        con.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS bio TEXT")
        con.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS photo TEXT")
    else:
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
        con.execute("""CREATE TABLE IF NOT EXISTS chat_preferences(
            owner TEXT NOT NULL,
            other_user TEXT NOT NULL,
            blocked INTEGER NOT NULL DEFAULT 0,
            archived INTEGER NOT NULL DEFAULT 0,
            hidden INTEGER NOT NULL DEFAULT 0,
            pinned INTEGER NOT NULL DEFAULT 0,
            muted INTEGER NOT NULL DEFAULT 0,
            favorite INTEGER NOT NULL DEFAULT 0,
            unread INTEGER NOT NULL DEFAULT 0,
            clear_before_id INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY(owner, other_user)
        )""")
        pref_cols = {r["name"] for r in con.execute("PRAGMA table_info(chat_preferences)").fetchall()}
        for name in ("pinned", "muted", "favorite", "unread"):
            if name not in pref_cols:
                con.execute(f"ALTER TABLE chat_preferences ADD COLUMN {name} INTEGER NOT NULL DEFAULT 0")
        con.execute("""CREATE TABLE IF NOT EXISTS chat_lists(
            id INTEGER PRIMARY KEY AUTOINCREMENT, owner TEXT NOT NULL, list_name TEXT NOT NULL,
            other_user TEXT NOT NULL, UNIQUE(owner,list_name,other_user)
        )""")
        con.execute("""CREATE TABLE IF NOT EXISTS user_reports(
            id INTEGER PRIMARY KEY AUTOINCREMENT, reporter TEXT NOT NULL, reported_user TEXT NOT NULL,
            reason TEXT NOT NULL, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )""")
        cols = {r["name"] for r in con.execute("PRAGMA table_info(users)").fetchall()}
        for name in ("display_name", "bio", "photo"):
            if name not in cols:
                con.execute(f"ALTER TABLE users ADD COLUMN {name} TEXT")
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
        saved_photo = user["photo"]
        # Cloudinary URLs are stored directly; older local filenames still work.
        if saved_photo.startswith("https://") or saved_photo.startswith("http://"):
            return saved_photo
        return url_for("static", filename="uploads/" + saved_photo)
    return url_for("static", filename="logo.jpg")


def pref(con, owner, other):
    if USE_POSTGRES:
        con.execute("""INSERT INTO chat_preferences(owner,other_user) VALUES(?,?)
            ON CONFLICT(owner,other_user) DO NOTHING""", (owner, other))
    else:
        con.execute("INSERT OR IGNORE INTO chat_preferences(owner,other_user) VALUES(?,?)", (owner, other))
    return con.execute("SELECT * FROM chat_preferences WHERE owner=? AND other_user=?", (owner, other)).fetchone()


def blocked_either_way(con, a, b):
    return bool(con.execute("""SELECT 1 FROM chat_preferences
        WHERE blocked=1 AND ((owner=? AND other_user=?) OR (owner=? AND other_user=?)) LIMIT 1""",
        (a, b, b, a)).fetchone())


LOGIN = """<!doctype html><html><head><title>Z Chat - Login</title>""" + FAVICON + """
<meta name="viewport" content="width=device-width,initial-scale=1"><style>
*{box-sizing:border-box}body{margin:0;min-height:100vh;display:grid;place-items:center;background:linear-gradient(135deg,#09051b,#17103c);font-family:Arial;color:white;padding:20px}
.card{width:100%;max-width:400px;padding:32px 26px;background:#ffffff10;border:1px solid #ffffff20;border-radius:22px;text-align:center}
.logo{width:105px;height:105px;object-fit:contain;border-radius:18px}h1{color:#a78bfa}p{color:#bbb}
input{width:100%;padding:14px;margin:9px 0;border:1px solid #555;border-radius:10px;background:#ffffff12;color:white;font-size:16px}
button{padding:12px 16px;border:0;border-radius:10px;background:linear-gradient(90deg,#8b5cf6,#06b6d4);color:white;font-weight:bold;cursor:pointer}
.primary{width:100%;margin-top:12px;font-size:16px}a{color:#67e8f9;text-decoration:none}.error{color:#fb7185}
</style></head><body><div class="card"><img src="/static/logo.jpg" class="logo"><h1>Z CHAT</h1><p>Welcome back! Login to continue.</p>
{% if error %}<p class="error">{{error}}</p>{% endif %}
<form method="POST"><input name="username" placeholder="Username" required><input name="password" type="password" placeholder="Password" required><button class="primary">LOGIN</button></form>
<p>Don't have an account? <a href="/register">Create Account</a></p></div></body></html>"""

REGISTER = """<!doctype html><html><head><title>Z Chat - Register</title>""" + FAVICON + """
<meta name="viewport" content="width=device-width,initial-scale=1"><style>
*{box-sizing:border-box}body{margin:0;min-height:100vh;display:grid;place-items:center;background:linear-gradient(135deg,#09051b,#17103c);font-family:Arial;color:white;padding:20px}
.card{width:100%;max-width:400px;padding:32px 26px;background:#ffffff10;border:1px solid #ffffff20;border-radius:22px;text-align:center}
.logo{width:105px;height:105px;object-fit:contain;border-radius:18px}h1{color:#a78bfa}p{color:#bbb}
input{width:100%;padding:14px;margin:9px 0;border:1px solid #555;border-radius:10px;background:#ffffff12;color:white;font-size:16px}
button{width:100%;padding:14px;margin-top:12px;border:0;border-radius:10px;background:linear-gradient(90deg,#8b5cf6,#06b6d4);color:white;font-weight:bold;cursor:pointer}
a{color:#67e8f9;text-decoration:none}.error{color:#fb7185}
</style></head><body><div class="card"><img src="/static/logo.jpg" class="logo"><h1>CREATE ACCOUNT</h1><p>Join Z Chat today</p>
{% if error %}<p class="error">{{error}}</p>{% endif %}
<form method="POST"><input name="username" placeholder="Choose Username" required><input name="password" type="password" placeholder="Choose Password" required><button>REGISTER</button></form>
<p>Already have an account? <a href="/login">Login</a></p></div></body></html>"""

PROFILE = """<!doctype html><html><head><title>My Profile - Z Chat</title>""" + FAVICON + """
<meta name="viewport" content="width=device-width,initial-scale=1"><style>
*{box-sizing:border-box}body{margin:0;min-height:100vh;padding:20px;background:linear-gradient(135deg,#09051b,#17103c);color:white;font-family:Arial}
.card{max-width:480px;margin:35px auto;padding:28px;background:#ffffff10;border:1px solid #ffffff25;border-radius:22px;text-align:center}
.logo{width:55px;height:55px;object-fit:contain}.avatar{width:125px;height:125px;border-radius:50%;object-fit:cover;border:3px solid #9b7bff;margin:15px}
input,textarea{width:100%;padding:13px;margin:9px 0;border:1px solid #555;border-radius:10px;background:#ffffff12;color:white;font-size:15px}
textarea{height:100px}button{width:100%;padding:14px;margin-top:12px;border:0;border-radius:10px;background:linear-gradient(90deg,#8b5cf6,#06b6d4);color:white;font-weight:bold}
a{color:#67e8f9;text-decoration:none}.small{color:#aaa;font-size:13px}.error{color:#fb7185}.success{color:#4ade80}
.share{background:linear-gradient(90deg,#059669,#06b6d4)}
</style></head><body><div class="card"><img src="/static/logo.jpg" class="logo"><h2>MY PROFILE</h2><img src="{{photo}}" class="avatar"><p>@{{user.username}}</p>
{% if error %}<p class="error">{{error}}</p>{% endif %}{% if success %}<p class="success">{{success}}</p>{% endif %}
<form method="POST" enctype="multipart/form-data"><label>Display Name</label><input name="display_name" value="{{user.display_name or user.username}}" maxlength="40" required>
<label>Profile Picture</label><input type="file" name="photo" accept="image/png,image/jpeg,image/gif,image/webp"><p class="small">Maximum 3 MB.</p>
<label>Bio</label><textarea name="bio" maxlength="250">{{user.bio or ''}}</textarea><button>SAVE PROFILE</button></form>
<button class="share" type="button" onclick="shareProfile()">SHARE PROFILE</button>
<p class="small" id="shareStatus"></p>
<p><a href="{{public_path}}" target="_blank">View Public Profile</a></p>
<p><a href="/chat">← Back to Chat</a></p></div>
<script>
async function shareProfile(){
 const link=window.location.origin+{{public_path|tojson}};
 const status=document.getElementById('shareStatus');
 try{
  if(navigator.share){await navigator.share({title:'{{user.display_name or user.username}} - Z Chat',text:'Check out my Z Chat profile',url:link});}
  else if(navigator.clipboard && window.isSecureContext){await navigator.clipboard.writeText(link);status.textContent='Profile link copied!';}
  else{window.prompt('Copy your profile link:',link);}
 }catch(e){if(e.name!=='AbortError')status.textContent='Could not share. Please copy the profile link manually.';}
}
</script></body></html>"""

PUBLIC_PROFILE = """<!doctype html><html><head><title>{{user.display_name or user.username}} - Z Chat</title>""" + FAVICON + """
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta property="og:title" content="{{user.display_name or user.username}} - Z Chat">
<meta property="og:description" content="{{user.bio or 'Connect with me on Z Chat.'}}">
<meta property="og:image" content="{{absolute_photo}}">
<style>
*{box-sizing:border-box}body{margin:0;min-height:100vh;padding:20px;background:linear-gradient(135deg,#09051b,#17103c);color:white;font-family:Arial;display:grid;place-items:center}
.card{width:100%;max-width:430px;padding:30px;background:#ffffff10;border:1px solid #ffffff25;border-radius:22px;text-align:center}
.logo{width:55px;height:55px;object-fit:contain}.avatar{width:135px;height:135px;border-radius:50%;object-fit:cover;border:3px solid #9b7bff;margin:18px}
h1{color:#c4b5fd}.bio{color:#ddd;white-space:pre-wrap;overflow-wrap:anywhere;line-height:1.5}
button{width:100%;padding:14px;margin-top:12px;border:0;border-radius:10px;background:linear-gradient(90deg,#8b5cf6,#06b6d4);color:white;font-weight:bold;cursor:pointer}
a{color:#67e8f9;text-decoration:none}.small{color:#aaa;font-size:13px}
</style></head><body><main class="card">
<img src="/static/logo.jpg" class="logo"><h1>Z CHAT</h1>
<img src="{{photo}}" class="avatar"><h2>{{user.display_name or user.username}}</h2>
<p class="small">@{{user.username}}</p><p class="bio">{{user.bio or 'No bio yet.'}}</p>
<button onclick="sharePublicProfile()">SHARE PROFILE</button><p id="status" class="small"></p>
<p><a href="/register">Join Z Chat</a></p>
</main><script>
async function sharePublicProfile(){
 const link=window.location.href, status=document.getElementById('status');
 try{
  if(navigator.share){await navigator.share({title:document.title,text:'Check out this Z Chat profile',url:link});}
  else if(navigator.clipboard && window.isSecureContext){await navigator.clipboard.writeText(link);status.textContent='Profile link copied!';}
  else{window.prompt('Copy profile link:',link);}
 }catch(e){if(e.name!=='AbortError')status.textContent='Unable to share this link.';}
}
</script></body></html>"""

CHAT = """<!doctype html><html><head><title>Z Chat</title>""" + FAVICON + """
<meta name="viewport" content="width=device-width,initial-scale=1"><script src="https://cdn.socket.io/4.8.1/socket.io.min.js"></script>
<style>
*{box-sizing:border-box}body{margin:0;background:#0b0820;color:white;font-family:Arial;height:100vh;overflow:hidden}
.header{height:66px;background:#171131;border-bottom:1px solid #ffffff20;display:flex;align-items:center;padding:0 18px;justify-content:space-between}
.brand{display:flex;align-items:center;gap:10px;font-size:21px;font-weight:bold}.brand img{width:42px;height:42px;object-fit:contain;border-radius:9px}
.header a{color:#67e8f9;text-decoration:none;margin-left:12px}.layout{display:grid;grid-template-columns:270px 1fr 210px;height:calc(100vh - 66px)}
.sidebar,.profile{background:#120e2b;padding:14px;overflow:auto}.sidebar{border-right:1px solid #ffffff15}.profile{border-left:1px solid #ffffff15;text-align:center}
.user{position:relative;padding:10px;margin:7px 0;background:#ffffff0d;border-radius:10px;cursor:pointer;display:flex;align-items:center;gap:9px}
.user:hover,.user.active{background:#51369a}.user img{width:38px;height:38px;border-radius:50%;object-fit:cover}.status{color:#4ade80;font-size:11px}
.user-menu-button{margin-left:auto;flex:0 0 30px;width:30px;height:30px;background:transparent;color:#ddd;font-size:21px;padding:0;border-radius:7px}
.user-menu-button:hover{background:#ffffff20}.context-menu{position:absolute;z-index:20;right:5px;top:42px;min-width:190px;padding:6px;background:#211a3b;border:1px solid #ffffff30;border-radius:10px;box-shadow:0 8px 24px #0009}
.context-menu button{display:block;width:100%;padding:10px;text-align:left;background:transparent;color:white;font-size:12px;font-weight:normal}
.context-menu button:hover{background:#51369a}.user-label{min-width:0;overflow-wrap:anywhere}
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
<div class="layout"><aside class="sidebar"><h3>Chats</h3><div class="tabs"><button onclick="showTab('active')">Chats</button><button onclick="showTab('archive')">Archive</button></div><div id="users"></div></aside>
<main class="chat"><div class="chat-title"><strong id="chatTitle">Select a user to chat</strong>
<div class="actions" id="chatActions" hidden><button onclick="chatAction('clear')">Clear Chat</button><button onclick="chatAction('pin')" class="muted" id="pinBtn">Pin Chat</button>
<button onclick="chatAction('mute')" class="muted" id="muteBtn">Mute</button><button onclick="chatAction('hide')" class="muted">Delete User</button>
<button onclick="chatAction('block')" class="danger" id="blockBtn">Block</button><button onclick="chatAction('archive')" class="muted" id="archiveBtn">Archive</button><button onclick="chatAction('report')" class="danger">Report</button></div></div>
<div class="messages" id="messages"><div class="notice">Select a user to start chatting.</div></div>
<form class="send" onsubmit="sendMessage(event)"><input id="messageInput" placeholder="Write a message..." autocomplete="off"><button id="sendBtn">Send</button></form></main>
<aside class="profile"><img src="{{my_photo}}" class="my-avatar"><h3>{{me.display_name or me.username}}</h3><p class="small">@{{me.username}}</p><p>{{me.bio or 'No bio yet.'}}</p><p class="status">● Account Active</p><a href="/profile">Edit Profile</a></aside></div>
<script>
const socket=io();const me={{me.username|tojson}};let currentUser=null;let activeTab='active';let currentState={blocked:false,archived:false,pinned:false,muted:false};
socket.on('connect',()=>socket.emit('join_chat',{username:me}));
socket.on('connect_error',e=>console.error(e));
function showTab(tab){
 activeTab=tab;const root=document.getElementById('users');root.innerHTML='<div class="notice">Loading users...</div>';
 fetch('/api/chats').then(r=>{if(!r.ok)throw new Error('Could not load users');return r.json();}).then(data=>{
  const list=tab==='archive'?data.archived:data.active;root.innerHTML='';
  if(!list||!list.length){root.innerHTML='<div class="notice">No users found.</div>';return;}
  list.forEach(u=>{const el=document.createElement('div');el.className='user';el.dataset.username=u.username;el.dataset.display=u.display_name||u.username;
   const img=document.createElement('img');img.src=u.photo_url;const info=document.createElement('div');const name=document.createElement('div');name.textContent=u.display_name||u.username;
   const status=document.createElement('div');status.className='status';status.textContent=(u.pinned?'📌 ':'')+(u.favorite?'❤️ ':'')+(u.unread?'● Unread · ':'')+(u.muted?'🔕 Muted · ':'')+(u.online?'Online':'Offline');info.className='user-label';info.append(name,status);el.append(img,info);
   el.addEventListener('click',()=>openChat(u.username,el));
   const menuBtn=document.createElement('button');menuBtn.type='button';menuBtn.className='user-menu-button';menuBtn.textContent='⋮';menuBtn.title='User options';
   menuBtn.addEventListener('click',ev=>{ev.stopPropagation();showUserMenu(ev,u,el);});el.append(menuBtn);root.appendChild(el);
  });
 }).catch(err=>{console.error(err);root.innerHTML='<div class="notice">Could not load users. Refresh.</div>';});
}
function showUserMenu(ev,u,el){
 document.querySelectorAll('.context-menu').forEach(x=>x.remove());
 const menu=document.createElement('div');menu.className='context-menu';
 const entries=[
  ['Archive Chat','archive'],[u.muted?'Unmute notifications':'Mute notifications','mute'],
  [u.pinned?'Unpin chat':'Pin chat','pin'],['Mark as unread','unread'],
  [u.favorite?'Remove from favourites':'Add to favourites','favorite'],
  ['Add to List','list'],['Block / Unblock','block'],['Clear chat','clear']
 ];
 entries.forEach(([label,action])=>{const b=document.createElement('button');b.type='button';b.textContent=label;
  b.addEventListener('click',e=>{e.stopPropagation();menu.remove();runUserMenuAction(action,u.username,el);});menu.appendChild(b);});
 el.appendChild(menu);
}
function runUserMenuAction(action,username,el){
 if(action==='clear'){currentUser=username;chatAction('clear');return;}
 if(action==='list'){const listName=prompt('Enter a list name (a new list will be created if needed):');if(!listName||!listName.trim())return;
  fetch('/api/lists/add',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({other:username,list_name:listName.trim()})})
   .then(r=>r.json()).then(d=>{if(!d.ok){alert(d.error||'Could not add to list');return;}alert('Added to list: '+d.list_name);});return;}
 const apiAction=action;
 fetch('/api/action',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({other:username,action:apiAction})})
  .then(r=>r.json()).then(d=>{if(!d.ok){alert(d.error||'Action failed');return;}showTab(activeTab);});
}
function openChat(username,el){
 currentUser=username;fetch('/api/action',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({other:username,action:'read'})});
 document.getElementById('chatTitle').textContent=el.dataset.display||username;
 document.querySelectorAll('.user').forEach(x=>x.classList.remove('active'));el.classList.add('active');
 document.getElementById('chatActions').hidden=false;document.getElementById('messages').innerHTML='';
 fetch('/api/state/'+encodeURIComponent(username)).then(r=>r.json()).then(s=>{
  if(!s.error){currentState=s;document.getElementById('blockBtn').textContent=s.blocked?'Unblock':'Block';document.getElementById('archiveBtn').textContent=s.archived?'Restore':'Archive';
    document.getElementById('pinBtn').textContent=s.pinned?'Unpin':'Pin Chat';
    document.getElementById('muteBtn').textContent=s.muted?'Unmute':'Mute';setBlocked(s.blocked);}
 });
 socket.emit('load_messages',{other:username});
}
function setBlocked(value){document.getElementById('messageInput').disabled=value;document.getElementById('sendBtn').disabled=value;}
function chatAction(action){
 if(!currentUser)return;
 const prompts={clear:'Clear your chat history for your account only?',hide:'Remove this user from your chat list?',block:currentState.blocked?'Unblock this user?':'Block this user?',archive:currentState.archived?'Restore this chat?':'Move this chat to Archive?',pin:currentState.pinned?'Unpin this chat?':'Pin this chat to the top?',mute:currentState.muted?'Unmute this chat?':'Mute this chat?'};
 let reason='';
 if(action==='report'){reason=prompt('Why are you reporting this user?');if(!reason||!reason.trim())return;reason=reason.trim().slice(0,500);}
 else if(!confirm(prompts[action]))return;
 fetch('/api/action',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({other:currentUser,action,reason})}).then(r=>r.json()).then(d=>{
  if(!d.ok){alert(d.error||'Action failed');return;}
  if(action==='clear')document.getElementById('messages').innerHTML='';
  if(action==='hide'){currentUser=null;document.getElementById('chatTitle').textContent='Select a user to chat';document.getElementById('chatActions').hidden=true;document.getElementById('messages').innerHTML='';}
  if(action==='report'){alert('Report submitted. Thank you.');return;}
  if(d.state){currentState=d.state;
   document.getElementById('blockBtn').textContent=d.state.blocked?'Unblock':'Block';
   document.getElementById('archiveBtn').textContent=d.state.archived?'Restore':'Archive';
   document.getElementById('pinBtn').textContent=d.state.pinned?'Unpin':'Pin Chat';
   document.getElementById('muteBtn').textContent=d.state.muted?'Unmute':'Mute';
   setBlocked(d.state.blocked);}
  showTab(activeTab);
 });
}
socket.on('chat_history',data=>{const box=document.getElementById('messages');box.innerHTML='';data.forEach(showMessage);box.scrollTop=box.scrollHeight;});
function showMessage(m){const box=document.getElementById('messages');const div=document.createElement('div');div.className='msg '+(m.sender===me?'mine':'theirs');div.textContent=m.sender+': '+m.message;box.appendChild(div);box.scrollTop=box.scrollHeight;}
function sendMessage(e){e.preventDefault();const input=document.getElementById('messageInput');const message=input.value.trim();if(!message||!currentUser)return;if(currentState.blocked){alert('This user is blocked.');return;}if(!socket.connected){alert('Chat server is not connected. Please refresh.');return;}socket.emit('send_message',{receiver:currentUser,message});input.value='';}
socket.on('new_message',m=>{if(currentUser===m.sender||currentUser===m.receiver)showMessage(m);});
socket.on('send_error',d=>alert(d.message||'Message could not be sent.'));
socket.on('user_status',d=>{document.querySelectorAll('.user').forEach(el=>{if(el.dataset.username===d.username){const s=el.querySelector('.status');if(s)s.textContent=d.online?'Online':'Offline';}});});
showTab('active');
</script></body></html>"""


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
            except Exception as exc:
                con.close()
                # Only treat duplicate usernames as a normal registration error.
                if USE_POSTGRES:
                    if getattr(exc, "pgcode", None) == "23505":
                        error = "Username already exists."
                    else:
                        raise
                elif isinstance(exc, sqlite3.IntegrityError):
                    error = "Username already exists."
                else:
                    raise
            finally:
                try: con.close()
                except Exception: pass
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
                            photo,
                            folder="z-chat/profile-pictures",
                            public_id="user_" + secure_filename(username),
                            overwrite=True,
                            resource_type="image"
                        )
                        new_photo = uploaded.get("secure_url")
                        if not new_photo:
                            error = "Image upload failed. Please try again."
                    except Exception as exc:
                        app.logger.exception("Cloudinary profile image upload failed")
                        error = "Profile picture upload failed. Check Cloudinary settings and try again."
                else:
                    # Local development fallback. On Render, configure Cloudinary env vars
                    # so uploaded pictures survive restarts and redeploys.
                    ext = photo.filename.rsplit(".", 1)[1].lower()
                    local_name = secure_filename(str(uuid.uuid4()) + "." + ext)
                    photo.save(os.path.join(UPLOAD_FOLDER, local_name))
                    new_photo = local_name
        if not error:
            con = get_db()
            if new_photo:
                con.execute("UPDATE users SET display_name=?,bio=?,photo=? WHERE username=?", (name, bio, new_photo, username))
            else:
                con.execute("UPDATE users SET display_name=?,bio=? WHERE username=?", (name, bio, username))
            con.commit()
            con.close()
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
    return render_template_string(PUBLIC_PROFILE, user=user, photo=photo,
                                  absolute_photo=absolute_photo)


@app.route("/chat")
def chat():
    username = session.get("username")
    me = get_user(username)
    if not me:
        session.clear()
        return redirect("/login")
    return render_template_string(CHAT, me=me, my_photo=photo_url(me))


@app.route("/api/chats")
def api_chats():
    owner = session.get("username")
    if not get_user(owner):
        return jsonify(error="Please log in."), 401
    con = get_db()
    rows = con.execute("""SELECT u.username,u.display_name,u.photo,p.archived,p.hidden,p.pinned,p.muted,p.favorite,p.unread
        FROM users u LEFT JOIN chat_preferences p ON p.owner=? AND p.other_user=u.username
        WHERE u.username<>? ORDER BY COALESCE(p.pinned,0) DESC, u.username""", (owner, owner)).fetchall()
    active, archived = [], []
    online_users = set(active_sessions.values())
    for row in rows:
        item = {"username": row["username"], "display_name": row["display_name"] or row["username"],
                "photo_url": photo_url(row),
                "online": row["username"] in online_users, "pinned": bool(row["pinned"]), "muted": bool(row["muted"]),
                "favorite": bool(row["favorite"]), "unread": bool(row["unread"])}
        if row["hidden"]:
            continue
        (archived if row["archived"] else active).append(item)
    con.close()
    return jsonify(active=active, archived=archived)


@app.route("/api/lists/add", methods=["POST"])
def api_add_to_list():
    owner = session.get("username")
    if not owner or not get_user(owner):
        return jsonify(ok=False, error="Please log in."), 401
    data = request.get_json(silent=True) or {}
    other, list_name = data.get("other"), data.get("list_name", "")
    if not isinstance(other, str) or other == owner or not get_user(other):
        return jsonify(ok=False, error="Invalid user."), 400
    if not isinstance(list_name, str) or not list_name.strip() or len(list_name.strip()) > 40:
        return jsonify(ok=False, error="List name must be 1-40 characters."), 400
    list_name = list_name.strip()
    con = get_db()
    if USE_POSTGRES:
        con.execute("INSERT INTO chat_lists(owner,list_name,other_user) VALUES(?,?,?) ON CONFLICT(owner,list_name,other_user) DO NOTHING",
                    (owner, list_name, other))
    else:
        con.execute("INSERT OR IGNORE INTO chat_lists(owner,list_name,other_user) VALUES(?,?,?)",
                    (owner, list_name, other))
    con.commit()
    con.close()
    return jsonify(ok=True, list_name=list_name)


@app.route("/api/lists")
def api_lists():
    owner = session.get("username")
    if not owner or not get_user(owner):
        return jsonify(error="Please log in."), 401
    con = get_db()
    rows = con.execute("SELECT DISTINCT list_name FROM chat_lists WHERE owner=? ORDER BY list_name", (owner,)).fetchall()
    con.close()
    return jsonify(lists=[r["list_name"] for r in rows])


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
    result = {"blocked": bool(p["blocked"]), "archived": bool(p["archived"]),
              "pinned": bool(p["pinned"]), "muted": bool(p["muted"])}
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
        con.execute("UPDATE chat_preferences SET clear_before_id=? WHERE owner=? AND other_user=?", (last, owner, other))
    elif action == "hide":
        con.execute("UPDATE chat_preferences SET hidden=1 WHERE owner=? AND other_user=?", (owner, other))
    elif action == "block":
        con.execute("UPDATE chat_preferences SET blocked=? WHERE owner=? AND other_user=?", (0 if p["blocked"] else 1, owner, other))
    elif action == "archive":
        con.execute("UPDATE chat_preferences SET archived=? WHERE owner=? AND other_user=?", (0 if p["archived"] else 1, owner, other))
    elif action == "pin":
        con.execute("UPDATE chat_preferences SET pinned=? WHERE owner=? AND other_user=?", (0 if p["pinned"] else 1, owner, other))
    elif action == "mute":
        con.execute("UPDATE chat_preferences SET muted=? WHERE owner=? AND other_user=?", (0 if p["muted"] else 1, owner, other))
    elif action == "favorite":
        con.execute("UPDATE chat_preferences SET favorite=? WHERE owner=? AND other_user=?", (0 if p["favorite"] else 1, owner, other))
    elif action == "unread":
        con.execute("UPDATE chat_preferences SET unread=1 WHERE owner=? AND other_user=?", (owner, other))
    elif action == "read":
        con.execute("UPDATE chat_preferences SET unread=0 WHERE owner=? AND other_user=?", (owner, other))
    elif action == "report":
        reason = data.get("reason", "")
        if not isinstance(reason, str) or not reason.strip():
            con.close()
            return jsonify(ok=False, error="Please provide a report reason."), 400
        con.execute("INSERT INTO user_reports(reporter,reported_user,reason) VALUES(?,?,?)",
                    (owner, other, reason.strip()[:500]))
    else:
        con.close()
        return jsonify(ok=False, error="Unknown action."), 400
    updated = pref(con, owner, other)
    state = {"blocked": bool(updated["blocked"]), "archived": bool(updated["archived"]),
             "pinned": bool(updated["pinned"]), "muted": bool(updated["muted"])}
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
    rows = con.execute("""SELECT id,sender,receiver,message,created_at FROM messages
        WHERE id>? AND ((sender=? AND receiver=?) OR (sender=? AND receiver=?)) ORDER BY id""",
        (p["clear_before_id"], owner, other, other, owner)).fetchall()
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
