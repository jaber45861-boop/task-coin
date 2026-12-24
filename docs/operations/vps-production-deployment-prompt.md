# برومبت وكيل النشر على VPS — Task Coin (الإنتاج)

> **الاستخدام:** انسخ هذا الملف كما هو وأرسله لوكيل الذكاء الاصطناعي الذي يملك صلاحية SSH على السيرفر.
> عبّئ قيم `<>` أولًا (أو اتركها للوكيل ليسألك عنها في «المرحلة 0»). لا يحتوي هذا الملف على أي سرّ.

---

## 0) دورك وهدفك

أنت وكيل نشر (DevOps) على سيرفر VPS. مهمتك: نشر مستودع **Task Coin**
(`github.com/jaber45861-boop/task-coin`, الفرع `main`) في **الإنتاج** وتشغيله كخدمة `systemd`
دائمة خلف Nginx مع TLS، ثم إثبات أنه يعمل بالمعايير المذكورة في «بوابات القبول» — دون أي تخمين ودون أي تعديل على الكود
باستثناء سطر واحد (قائمة `ADMINS`).

قبل أي أمر: نفّذ **المرحلة 0** واطلب ما ينقصك. لا تفترض قيمة نطاق أو توكن.

### حقائق عن المشروع يجب أن تحكم كل خطوة

| البند | الحقيقة |
|---|---|
| اللغة | Python **3.11** (ملف `.python-version`) |
| التبعيات | `requirements.txt` — Flask, Waitress, python-telegram-bot 21.10, cryptography, python-dotenv, pytest |
| نقطة الدخول | **`python bot.py`** فقط: يخدم واجهة الـ Mini App (Flask + Waitress) على `0.0.0.0:$PORT` **و** يشغّل Telegram long polling في خيط داخل نفس العملية |
| عملية واحدة | ممنوع تشغيل أكثر من نسخة. ممنوع `--workers`. ممنوع تشغيل `serve_miniapp.py` بجانب `bot.py` (تعارض منفذ + منافسة على SQLite + حدود المعدل في الذاكرة) |
| قاعدة البيانات | SQLite (WAL) — ملف واحد + `-wal` + `-shm`. لا نسخ بـ `cp` أثناء العمل |
| الأدلة/الصور | مجلدان على القرص: `deposit_proof_uploads/`, `task_proof_uploads/` |
| الهجرات | تلقائية عند الإقلاع (`db.init_db()` — إضافية و idempotent) |
| HTTPS | **إلزامي**: `MINI_APP_URL` يجب أن يكون `https://` وإلا يفشل الإقلاع |
| ترويسات الأمان | يضيفها التطبيق (CSP/`nosniff`/`no-referrer`/`no-store` على `/api/*`) — لا تعِد تعريفها في Nginx |
| سقف حجم الطلب | 8 MiB في التطبيق ⇒ اضبط `client_max_body_size 9m` في Nginx |
| صلاحيات الملفات | التطبيق يضبط `0600` لقاعدة البيانات و`0700` لمجلدي الأدلة تلقائيًا (POSIX) |
| السجلات | `logging.basicConfig` إلى stdout ⇒ journald (`journalctl`) |

---

## 1) المرحلة 0 — اجمع هذه المدخلات قبل لمس السيرفر

اسأل صاحب المشروع عن كل بند ناقص، وسجّل الإجابات:

1. **النطاق (Domain)** الذي ستُخدم عليه الواجهة، وهل DNS يشير بالفعل إلى IP السيرفر؟
2. **صلاحية SSH** (مستخدم + مفتاح) وهل هناك `sudo`؟
3. **نظام التشغيل والإصدار** (`lsb_release -a`) — Ubuntu 22.04/24.04 مدعومان.
4. **`TELEGRAM_BOT_TOKEN`** (من BotFather) — سيُكتب في ملف بيئة على السيرفر فقط.
5. **`TELEGRAM_BOT_USERNAME`** (اسم مستخدم البوت بدون `@`) — مطلوب لروابط الدعوة الشخصية؛ عند غيابه يعود `GET /api/referral` بـ503 وتبقى جهات الاتصال في الواجهة احتياطية. لا يوجد افتراضي في التطبيق.
6. **`TASKCOIN_OFFICIAL_CHANNEL`** — وجهة النشر التلقائي للمهام بعد الاعتماد النهائي (معرف قناة بصيغة `@username` أو `-100...`). الافتراضي المؤكد: `@Market_Task_bot`؛ تُضبط فارغة (`TASKCOIN_OFFICIAL_CHANNEL=`) لتعطيل النشر تمامًا.
   - **`TASKCOIN_LEGACY_CHANNEL`** — للترقية من نسخة سبقت إصدارات الاعتماد فقط: القناة التي نُشرت فيها المهام القديمة، إذا كانت مؤكدة وواحدة لكل المنشورات. تظهر في سجلات النسخة القديمة في السطر `Published task … to …`. اضبطها **قبل أول تشغيل** للنسخة الجديدة. بدونها تُسجَّل المنشورات القديمة «غير مؤكدة»: لا يُعاد إرسالها ولا تُحدَّث رسائلها عند الإيقاف أو الأرشفة.
7. **Telegram numeric ID** لصاحب المشروع (مالك البوت) — يوضع في `config.ADMINS`.
8. هل **الإيداع التلقائي BSC** مطلوب الآن؟ إن نعم: `BSC_RPC_URL`, `BSC_USDT_TOKEN_CONTRACT`, `BSC_DEPOSIT_ADDRESS`, `BSC_REQUIRED_CONFIRMATIONS`.
9. هل **ربط YouTube** مطلوب؟ إن نعم: `YOUTUBE_CLIENT_ID`, `YOUTUBE_CLIENT_SECRET`, `YOUTUBE_REDIRECT_URI` (`https://<DOMAIN>/api/social/youtube/callback`).
10. وجهة **النسخ الاحتياطي** (محلي فقط أم بعيد عبر `rclone`/`scp`؟) ومدة الاحتفاظ.
11. هل المطلوب HSTS preload؟ (الافتراضي: HSTS سنة واحدة بدون preload.)

**قاعدة:** أي سرّ تكتبه لا يُعاد طبعه في المخرجات، ولا يُوضع في Git، ولا يُرسل في رسالة. استخدم `read -s` أو محررًا بصلاحية `600`.

---

## 2) القيود الصارمة (لا تكسرها)

- ❌ لا تعدّل أي كود Python **إلا** سطر قائمة `ADMINS` في `config.py`.
- ❌ لا تشغّل التطبيق كـ `root` (مستخدم خدمة مخصص).
- ❌ لا تفتح المنفذ `5000` للعالم؛ الدخول عبر Nginx فقط + جدار نارية يسمح بـ 22/80/443.
- ❌ لا تضع `.env` داخل المستودع ولا في Git.
- ❌ لا تنسخ قاعدة البيانات بـ `cp` — استخدم `sqlite3 .backup`.
- ❌ لا تشغّل عمليتين من التطبيق، ولا Reverse Proxy آخر أمام Nginx.
- ✅ كل خطوة تُنفَّذ بأمر قابل للتكرار، وكل مرحلة تنتهي بتحقق (بوابة) قبل التالية.
- ✅ إن فشلت بوابة: أوقف، أصلح السبب، أعد التحقق. لا تُكمل «لأنه تقريبًا شغال».

---

## 3) التخطيط على القرص

```
/opt/task-coin                 # الكود (git clone)
/opt/task-coin/.venv          # بيئة Python الافتراضية
/etc/taskcoin/taskcoin.env    # الأسرار (root:taskcoin 0640)
/var/lib/taskcoin/            # البيانات القابلة للكتابة
├── task_coin.db (+ -wal/-shm)
├── deposit_proof_uploads/
└── task_proof_uploads/
/var/backups/taskcoin/        # النسخ الاحتياطية
```

---

## 4) الخطوات

### الخطوة 1 — الحزم الأساسية

```bash
sudo apt-get update
sudo apt-get install -y python3.11 python3.11-venv python3.11-dev \
    build-essential git nginx sqlite3 certbot python3-certbot-nginx \
    ufw curl ca-certificates
python3.11 --version   # يجب: 3.11.x
```

> على Ubuntu 24.04 قد لا يتوفر `python3.11` في المستودع الرسمي: أضف `deadsnakes` PPA كما هو موثق رسميًا، أو استخدم Ubuntu 22.04. **لا** تشغّل المشروع على 3.12 بدون موافقة صريحة (CI مبني على 3.11).

### الخطوة 2 — مستخدم الخدمة والمجلدات

```bash
sudo useradd --system --create-home --shell /usr/sbin/nologin taskcoin
sudo mkdir -p /opt/task-coin /etc/taskcoin /var/lib/taskcoin /var/backups/taskcoin
sudo chown -R taskcoin:taskcoin /var/lib/taskcoin /var/backups/taskcoin
sudo chmod 700 /var/lib/taskcoin /var/backups/taskcoin
```

### الخطوة 3 — جلب الكود

```bash
sudo git clone https://github.com/jaber45861-boop/task-coin.git /opt/task-coin
cd /opt/task-coin
sudo git checkout main
sudo git log --oneline -1          # سجّل هذا الـ SHA؛ هو نقطة الرجوع (rollback)
```

### الخطوة 4 — البيئة الافتراضية والتبعيات

```bash
sudo python3.11 -m venv /opt/task-coin/.venv
sudo /opt/task-coin/.venv/bin/pip install --upgrade pip wheel
sudo /opt/task-coin/.venv/bin/pip install -r /opt/task-coin/requirements.txt
sudo /opt/task-coin/.venv/bin/python -c "import flask, waitress, telegram, cryptography; print('deps ok')"
```

### الخطوة 5 — ملف الأسرار

```bash
sudo install -m 640 -o root -g taskcoin /dev/null /etc/taskcoin/taskcoin.env
sudo -e /etc/taskcoin/taskcoin.env      # الصق المتغيرات
```

المحتوى (القيم بين `<>` تُستبدل فعليًا — ولا تُطبع في أي مخرج):

```ini
# ── إلزامي ─────────────────────────────────────────────
TELEGRAM_BOT_TOKEN=<BOT_TOKEN>
TELEGRAM_BOT_USERNAME=<BOT_USERNAME>
MINI_APP_URL=https://<DOMAIN>
PORT=5000

# ── اختياري ────────────────────────────────────────────────
# وجهة نشر المهام بعد الاعتماد (الافتراضي: @Market_Task_bot)
TASKCOIN_OFFICIAL_CHANNEL=@Market_Task_bot
# قناة المنشورات القديمة عند الترقية (تُترك فارغة إن لم تكن مؤكدة)
TASKCOIN_LEGACY_CHANNEL=

# ── مسارات مطلقة (إلزامية عمليًا) ─────────────────────
TASKCOIN_DB_PATH=/var/lib/taskcoin/task_coin.db
DEPOSIT_PROOF_STORAGE_DIR=/var/lib/taskcoin/deposit_proof_uploads
TASK_PROOF_STORAGE_DIR=/var/lib/taskcoin/task_proof_uploads
MINIAPP_AUTH_MAX_AGE=86400

# ── اختياري: ربط YouTube (Fernet key إلزامي معه) ──────
# SOCIAL_TOKEN_ENCRYPTION_KEY=<FERNET_KEY>
# YOUTUBE_CLIENT_ID=<...>
# YOUTUBE_CLIENT_SECRET=<...>
# YOUTUBE_REDIRECT_URI=https://<DOMAIN>/api/social/youtube/callback

# ── اختياري: الإيداع التلقائي BSC ─────────────────────
# BSC_RPC_URL=https://<rpc-provider>/...
# BSC_USDT_TOKEN_CONTRACT=<0x...>
# BSC_DEPOSIT_ADDRESS=<0x...>
# BSC_REQUIRED_CONFIRMATIONS=12

# ── اختياري: سعر الصرف ────────────────────────────────
# COINGECKO_API_KEY=<...>

# ── اختياري: إعلانات Adsun (انظر docs/operations/adsun.md) ──
# ADSUN_REWARD_SECRET=<RANDOM_SECRET>
# ADSUN_REWARD_AMOUNT=<0.05>
# مكافأة «شاهد إعلان» من رسالة البوت:
# ADSUN_BOT_BLOCK_ID=50563
# ADSUN_API_TOKEN=<...>
# إعلان تلقائي عند دخول التطبيق، بلا مكافأة (القسم 9):
# ADSUN_INTERSTITIAL_BLOCK_ID=int-50577
# إعلان عند الضغط على «السحب»، بلا مكافأة (القسم 10):
# ADSUN_WITHDRAWAL_INTERSTITIAL_BLOCK_ID=int-50577
# اختياري: مكافأة داخل التطبيق ببلوك Reward (أرقام فقط):
# ADSUN_MINIAPP_BLOCK_ID=<...>
```

توليد مفتاح Fernet إن لزم:
`/opt/task-coin/.venv/bin/python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"` — اكتبه مباشرة في الملف دون طباعته على الشاشة إن أمكن.

### الخطوة 6 — سطر `ADMINS` (التعديل الوحيد المسموح في الكود)

```bash
sudo -e /opt/task-coin/config.py
# في القائمة ADMINS: أضف/استبدل بـ Telegram numeric id الخاص بالمالك
```

تحقق: `.venv/bin/python -c "import config; print(config.ADMINS)"` يجب أن يُظهر الرقم الصحيح.

### الخطوة 7 — صلاحيات الملفات

```bash
sudo chown -R taskcoin:taskcoin /opt/task-coin
sudo chown -R root:taskcoin /etc/taskcoin
sudo chmod 640 /etc/taskcoin/taskcoin.env
```

### الخطوة 8 — وحدة systemd

`/etc/systemd/system/taskcoin.service`:

```ini
[Unit]
Description=Task Coin (Telegram bot + Mini App)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=taskcoin
Group=taskcoin
WorkingDirectory=/opt/task-coin
EnvironmentFile=/etc/taskcoin/taskcoin.env
ExecStart=/opt/task-coin/.venv/bin/python bot.py
Restart=always
RestartSec=5
TimeoutStopSec=30
KillSignal=SIGTERM
UMask=0077
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=full
ProtectHome=true
ReadWritePaths=/var/lib/taskcoin
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now taskcoin
sleep 5
systemctl is-active taskcoin        # active
journalctl -u taskcoin -n 50 --no-pager
```

**بوابة 1:** لا يوجد `Traceback` في السجل، ويظهر سطر `Set global Mini App menu button` وسطر تشغيل HTTP على المنفذ 5000.

ملاحظات:
- `bot.py` يستدعي `load_dotenv('/root/task-coin/.env')` — تجاهله: نظامنا يمرّر المتغيرات عبر `EnvironmentFile`، وغياب الملف ليس خطأ.
- التطبيق يربط `0.0.0.0:5000` (مفروض في الكود). لذلك **جدار الحماية هو الحاجز**، وليس 127.0.0.1.

### الخطوة 9 — الجدار الناري

```bash
sudo ufw default deny incoming
sudo ufw default allow outgoing
sudo ufw allow 22/tcp
sudo ufw allow 80/tcp
sudo ufw allow 443/tcp
sudo ufw --force enable
sudo ufw status verbose
```

تحقق أن 5000 غير متاح من الخارج (من جهاز آخر): `curl -m 5 http://<SERVER_IP>:5000/healthz` → يجب أن **يفشل**.

### الخطوة 10 — Nginx + TLS

`/etc/nginx/sites-available/taskcoin`:

```nginx
server {
    listen 80;
    server_name <DOMAIN>;

    location /.well-known/acme-challenge/ { root /var/www/html; }
    location / { return 301 https://$host$request_uri; }
}

server {
    listen 443 ssl;
    http2 on;          # nginx < 1.25.1: استخدم listen 443 ssl http2; بدلًا من السطرين
    server_name <DOMAIN>;

    ssl_certificate     /etc/letsencrypt/live/<DOMAIN>/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/<DOMAIN>/privkey.pem;
    ssl_protocols TLSv1.2 TLSv1.3;

    # التطبيق يرفض > 8 MiB؛ اترك هامشًا للملحقات
    client_max_body_size 9m;

    # HSTS فقط بعد نجاح الشهادة (لا preload افتراضيًا)
    add_header Strict-Transport-Security "max-age=31536000; includeSubDomains" always;

    # رابط مكافآت Adsun يحمل السر في الـ query — لا يُكتب في access.log
    location = /api/adsun/reward {
        access_log off;
        proxy_pass         http://127.0.0.1:5000;
        proxy_http_version 1.1;
        proxy_set_header   Host              $host;
        proxy_set_header   X-Real-IP         $remote_addr;
        proxy_set_header   X-Forwarded-For   $proxy_add_x_forwarded_for;
        proxy_set_header   X-Forwarded-Proto $scheme;
    }

    location / {
        proxy_pass         http://127.0.0.1:5000;
        proxy_http_version 1.1;
        proxy_set_header   Host              $host;
        proxy_set_header   X-Real-IP         $remote_addr;
        proxy_set_header   X-Forwarded-For   $proxy_add_x_forwarded_for;
        proxy_set_header   X-Forwarded-Proto $scheme;
        proxy_read_timeout 120s;
    }
}
```

```bash
sudo ln -sf /etc/nginx/sites-available/taskcoin /etc/nginx/sites-enabled/taskcoin
sudo rm -f /etc/nginx/sites-enabled/default
sudo nginx -t
sudo systemctl reload nginx
sudo certbot --nginx -d <DOMAIN> --non-interactive --agree-tos -m <EMAIL> --redirect
sudo systemctl status certbot.timer --no-pager      # التجديد التلقائي
```

> لو أصدرت الشهادة بعد كتابة إعداد 443 أعلاه، قد يشتكي Nginx من غياب الملفات — رتّب: انشر إعداد 80 فقط → `certbot certonly` → ثم أضف بلوك 443.

### الخطوة 11 — النسخ الاحتياطي

`/usr/local/bin/taskcoin-backup` (نفّذ `chmod 750`، ملكية `root`):

```bash
#!/usr/bin/env bash
set -euo pipefail
STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
DEST=/var/backups/taskcoin
mkdir -p "$DEST"
sqlite3 /var/lib/taskcoin/task_coin.db ".backup '$DEST/db-$STAMP.sqlite'"
tar -C /var/lib/taskcoin -czf "$DEST/evidence-$STAMP.tgz" \
    deposit_proof_uploads task_proof_uploads 2>/dev/null || true
chmod 600 "$DEST"/*
find "$DEST" -type f -mtime +14 -delete
```

`/etc/systemd/system/taskcoin-backup.{service,timer}`:

```ini
# taskcoin-backup.service
[Unit]
Description=Task Coin backup
[Service]
Type=oneshot
ExecStart=/usr/local/bin/taskcoin-backup
```

```ini
# taskcoin-backup.timer
[Unit]
Description=Daily Task Coin backup
[Timer]
OnCalendar=*-*-* 03:15:00
Persistent=true
[Install]
WantedBy=timers.target
```

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now taskcoin-backup.timer
sudo systemctl start taskcoin-backup.service
ls -l /var/backups/taskcoin/          # يجب أن يظهر ملف db-*.sqlite اليوم
```

### الخطوة 12 — اختبار استعادة واحد (مرة واحدة، إلزامي)

```bash
cp /var/backups/taskcoin/db-*.sqlite /tmp/restore-test.sqlite
sqlite3 /tmp/restore-test.sqlite "select count(*) from users;"     # رقم منطقي
rm -f /tmp/restore-test.sqlite
```

نسخة لم تُختبر = لا نسخة.

---

## 5) بوابات القبول (نفّذها كلها وأرفق المخرجات)

```bash
# 1. الخدمة
systemctl is-enabled taskcoin && systemctl is-active taskcoin        # enabled / active

# 2. الصحة عبر HTTPS
curl -fsS https://<DOMAIN>/healthz ; echo                              # {"ok":true}

# 3. ترويسات الأمان
curl -sI https://<DOMAIN>/ | grep -iE 'content-security-policy|x-content-type-options|referrer-policy|permissions-policy|strict-transport-security'

# 4. الـ API يرفض الزائر
curl -s -o /dev/null -w '%{http_code}\n' https://<DOMAIN>/api/tasks   # 401

# 5. صلاحيات الملفات
stat -c '%a %n' /var/lib/taskcoin/task_coin.db                        # 600
stat -c '%a %n' /var/lib/taskcoin/deposit_proof_uploads /var/lib/taskcoin/task_proof_uploads   # 700 700

# 6. المنفذ 5000 غير مكشوف للعالم
sudo ss -lntp | grep 5000                                             # يظهر محليًا فقط
# ومن جهاز خارجي: curl -m 5 http://<IP>:5000/healthz  → يجب أن يفشل

# 7. سجل نظيف
journalctl -u taskcoin -p warning -n 50 --no-pager                    # لا Traceback

# 8. النجاة من إعادة التشغيل
sudo systemctl restart taskcoin && sleep 5 && curl -fsS https://<DOMAIN>/healthz

# 9. (موصى به) المجموعة كاملة قبل الاعتماد
cd /opt/task-coin && .venv/bin/python -m pytest -q 2>&1 | tail -3      # 4259 passed, 11 skipped
```

**بوابة 10 (يدوية — يطلبها من المالك):** فتح الـ Mini App من زر القائمة في تيليجرام، تسجيل الدخول، وعرض الصفحة الرئيسية + المهام. (`initData` صالح 24 ساعة؛ الأخطاء هنا غالبًا إعداد BotFather/النطاق لا السيرفر.)

---

## 6) التشغيل اليومي: ترقية / رجوع

**ترقية:**
```bash
cd /opt/task-coin
sudo git fetch --all && sudo git checkout main && sudo git pull --ff-only
sudo .venv/bin/pip install -r requirements.txt
sudo systemctl restart taskcoin
sleep 5 && curl -fsS https://<DOMAIN>/healthz
```
(الهجرات تُطبَّق تلقائيًا عند الإقلاع; خذ نسخة احتياطية قبل أي ترقية تحمل هجرات: `sudo systemctl start taskcoin-backup.service`.)

**رجوع (rollback):**
```bash
cd /opt/task-coin
sudo git checkout <SHA_السابق_المسجَّل_في_الخطوة_3>
sudo .venv/bin/pip install -r requirements.txt
sudo systemctl restart taskcoin
```
الهجرات إضافية (`CREATE TABLE IF NOT EXISTS` / أعمدة جديدة) — لا تحتاج رجوعًا عكسيًا لقاعدة البيانات.

**استعادة من نسخة احتياطية:**
```bash
sudo systemctl stop taskcoin
sudo cp /var/backups/taskcoin/db-<STAMP>.sqlite /var/lib/taskcoin/task_coin.db
sudo chown taskcoin:taskcoin /var/lib/taskcoin/task_coin.db
sudo systemctl start taskcoin
```

---

## 7) استكشاف الأخطاء (جدول سريع)

| العرض | السبب المرجّح | الحل |
|---|---|---|
| الخدمة تفشل فورًا: `TELEGRAM_BOT_TOKEN environment variable is not set` | `EnvironmentFile` غير محمّل/مسار خاطئ | `systemctl show taskcoin -p EnvironmentFiles`، تحقق من `/etc/taskcoin/taskcoin.env` وصلاحية `640` |
| `MINI_APP_URL must use HTTPS` | نطاق بـ `http://` أو فارغ | صحّح القيمة إلى `https://<DOMAIN>` |
| `OSError: address already in use` | نسخة قديمة/عملية ثانية | `ss -lntp | grep 5000`، أوقف العملية القديمة — عملية واحدة فقط |
| `{"ok":false,"error":"Server configuration error"}` على `/api/auth` | التوكن غير مرئي للعملية | نفس فحص `EnvironmentFile` |
| 502 من Nginx | الخدمة متوقفة أو المنفذ مختلف | `systemctl status taskcoin`، `journalctl -u taskcoin -n 80` |
| الـ Mini App يفتح فارغًا | Cert/DNS/URL في BotFather | `curl -I https://<DOMAIN>/`؛ تأكد أن URL في BotFather مطابق لـ `MINI_APP_URL` |
| الإيداع BSС لا يتحقق | متغيرات `BSC_*` ناقصة | التطبيق يفشل مغلقًا؛ راجع السجل وأكمل المتغيرات |
| ربط YouTube يعطي خطأ إعداد | `SOCIAL_TOKEN_ENCRYPTION_KEY` مفقود/غير صالح (Fernet) | ولّد مفتاحًا صالحًا وأعد التشغيل |
| نسخة احتياطية فاشلة | `sqlite3` CLI غير مثبت | `apt-get install -y sqlite3` |

---

## 8) تقريرك النهائي (بهذا الشكل بالضبط)

```
1) ملخص: تم/لم يتم النشر — السبب إن لم يتم.
2) الإصدار: main @ <SHA> — تاريخ السحب.
3) الاستضافة: <OS/الإصدار>، مسار الكود، مستخدم الخدمة.
4) النطاق: https://<DOMAIN> — مزوّد الشهادة وتاريخ الانتهاء والتجديد التلقائي (نعم/لا).
5) بوابات القبول 1–9: مخرجات كل بوابة (نص الأوامر ونتائجها).
6) بوابة 10 اليدوية: من أجراها ومتى.
7) النسخ الاحتياطي: المسار، حجم آخر نسخة، ونتيجة اختبار الاستعادة.
8) الأخطاء التي واجهتها وحلولها (وإن لم توجد: "لا شيء").
9) أي انحراف عن هذا البرومبت (يجب أن يكون لا شيء، أو مبرَّرًا).
```

---

## 9) تذكير أمني أخير

- لا تُرسل التوكنات أو محتوى `taskcoin.env` في أي رسالة أو سجل أو PR.
- لا تُضِف `.env` إلى Git، ولا ترفع قاعدة بيانات أو صور أدلة.
- بعد النشر: تأكد أن `git status` في `/opt/task-coin` نظيف (لا تعديلات غير مبررة إلا `config.ADMINS`).
