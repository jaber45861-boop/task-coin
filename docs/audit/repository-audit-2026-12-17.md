# فحص المستودع — Task Coin

- **التاريخ:** 2026-12-17
- **الفرع:** `arena/a672f068-task-coin` (الأساس: `1b1c897`)
- **نطاق الفحص:** البنية، الكود، الاختبارات، خط CI، إعدادات النشر، الأمان، والنظافة العامة للمستودع.

---

## 1) ملخص تنفيذي

المستودع مشروع بوت تيليجرام + Mini App لمنصة مهام مالية (Tasks / Wallet / Deposits / Withdrawals / Referrals)
بمستوى هندسي مرتفع فعلاً: تدفق أموال بوحدات صحيحة (integer atomic units)، معاملات `BEGIN IMMEDIATE`،
تحقق HMAC صحيح لـ Telegram `initData`، تشفير Fernet لتوكنات OAuth، وتغطية اختبارات ضخمة (4221 اختبارًا).

لكن الفحص كشف **4 مشكلات عالية الأثر** و**10 مشكلات متوسطة**، أهمها:

1. **سباق (race) في تسجيل المستخدم الجديد** ينتج `IntegrityError` → 500 في أول فتح للتطبيق.
2. **فجوة وظيفية:** نقطة رفع صورة إثبات المهمة موجودة في الخادم لكنها **غير موصولة بأي واجهة** في العميل.
3. **تناقضات في إعدادات التشغيل** (Procfile / serve_miniapp / bot.py / إصدار بايثون).
4. **CI يشغّل 73 ملف اختبار فقط من 114**، ولذلك بقيت ١٣ اختبارًا فاشلًا غير مرئي في القائمة الرئيسية.

النتيجة: المشروع **قابل للتشغيل**، لكن يحتاج إصلاحات محدودة قبل الاعتماد عليه في الإنتاج.

---

## 2) نظرة عامة

| البند | القيمة |
|---|---|
| ملفات متتبَّعة في Git | 216 |
| وحدات Python إنتاجية | 71 (41,410 سطرًا) |
| ملفات اختبار | 114 (80,168 سطرًا) |
| Mini App (JS / CSS) | 4,620 / 2,271 سطرًا |
| اختبارات مجموعة pytest | 4,221 (11 متخطاة) |
| التقنيات | Python 3.11, python-telegram-bot 21.10, Flask, Waitress, SQLite (WAL), pytest |
| نقاط الدخول | `bot.py` (HTTP + polling) و`serve_miniapp.py` (HTTP فقط) و`Procfile` |

**المعمارية:** طبقات واضحة ومفصولة بشكل جيد:
`db.py` (مخطط + معاملات) → خدمات النطاق (`ledger.py`, `wallet.py`, `withdrawal_*`, `deposit_*`, `task_*`, `rate_*`) →
واجهات (`task_routes.py`, `withdrawal_routes.py`, `deposit_routes.py`, `social_routes.py`) → واجهة تلجرام (`bot.py`, `admin_control.py`).
لا يوجد SQL مكتوب داخل معالجات HTTP، ولا `eval`/`exec`/`subprocess`/`pickle` في أي مكان.

---

## 3) حالة الاختبارات (تشغيل فعلي)

```
14 failed, 4196 passed, 11 skipped in ~103s
```
(تشغيلٌ آخر أعطى `15 failed` لأن `test_admin_isolation` يمر منفردًا ويفشل أحيانًا في التشغيل الكامل = **اختبار غير معزول**.)

| # | الاختبار الفاشل | التصنيف | السبب |
|---|---|---|---|
| 1 | `test_admin_channels.py::TestNoDuplication::test_26_no_sql_in_admin_control` | اختبار هش | الحارس النصي يبحث عن `"DELETE "` فيصدف أنه يطابق اسم الثابت `MSG_DEPENDENCIES_BLOCK_DELETE = (` في `admin_control.py:184` |
| 2 | `test_task_funding.py::test_15_deleting_a_funded_task_keeps_ledger_and_wallet_history` | اختبار قديم | يتوقع حذف مهمة ممولة، لكن `db.delete_task` (سطر 2364) أصبح يمنع الحذف عند وجود أي تبعية — سلوك أحدث وأكثر أمانًا |
| 3–14 | `test_miniapp_manual_proof_ui.py` (12 اختبارًا) | فجوة وظيفية حقيقية | تتوقع عناصر رفع صورة (`task-proof-file`, `task-proof-preview`, `task-proof-remove`, `task-proof-upload-status`) في `miniapp/js/tasks.js` وهي غير موجودة |

---

## 4) النتائج حسب الخطورة

### 🔴 عالية

#### H1 — سباق في `db.register_user` يسبب 500 لأول مستخدم جديد
`db.py:2607` يقرأ ثم يُدخل بدون معالجة قيد `UNIQUE`:

```python
existing = get_user(user_id)      # فحص
if existing: return False
...
conn.execute("INSERT INTO users ...")  # لا معالجة لـ IntegrityError
```

وكل معالج HTTP يستدعي `_ensure_user` (مثال: `task_routes.py:253`)، والـ Mini App يطلق عدة طلبات متوازية
(`/api/me`, `/api/tasks`, …) عند أول فتح. إثبات عملي:

```
12 خيطًا متوازيًا على نفس المستخدم الجديد → errors: 1 ['IntegrityError: UNIQUE constraint failed: users.user_id']
```

**الإصلاح:** استخدام `INSERT ... ON CONFLICT(user_id) DO NOTHING` (أو التقاط `IntegrityError` وإرجاع `False`)
داخل معاملة واحدة، مع إبقاء `get_user` للقراءة فقط.

#### H2 — رفع صورة إثبات المهمة غير موصول بالواجهة (ميزة ميتة + 12 اختبارًا فاشلًا)
- الخادم: `POST /api/tasks/<id>/proof-image` موجود ومحمي ومختبر (`task_routes.py:948`، `test_task_proof_image.py` ينجح).
- العميل: لا يوجد أي استدعاء لـ `proof-image` في `miniapp/js/*.js`؛ `tasks.js:414-431` يعرض **نصًا فقط** (`proofInput.type = 'text'`).
- النتيجة: لا يستطيع العامل إرسال صورة إثبات أبدًا، و`task_proof_storage` + مجلد `task_proof_uploads` بلا استخدام.
- المقارنة: مسار الإيداع مكتمل (`deposit.js:440` فيه `deposit-proof-file` + معاينة + إزالة)، فالفجوة في مسار المهام فقط.

**الإصلاح:** إضافة حقل ملف + معاينة محلية + إزالة + حالة رفع إلى `miniapp/js/tasks.js`، مع رفع multipart
إلى `/api/tasks/${task.id}/proof-image` ثم إرسال `proof_ref` الناتج إلى `/submit` (هذا حرفيًا ما تصفه اختبارات MT-ADMIN-34/17).

#### H3 — تناقض إعدادات التشغيل والنشر
| الملف | ما يقوله |
|---|---|
| `Procfile` | `web: python serve_miniapp.py` + `worker: python bot.py` |
| `bot.py:1828` | «WispByte runs only `python bot.py` — no Procfile, no second process» |
| `serve_miniapp.py` | يبني تطبيق Flask خاصًا به ويستمع على `PORT` بنفسه |

إذا شغّلت المنصة `web` و`worker` معًا (Heroku/Railway/Replit) فسيحاول **العملان** ربط نفس `PORT`
→ `OSError: address already in use`، أو خدمة نسختين مختلفتين من نفس الـ API.
كذلك `bot.py:1581 (create_mini_app)` و`serve_miniapp.py` يعيدان تسجيل نفس الـ blueprints في ملفين منفصلين (انحراف مستقبلي مؤكد).

**الإصلاح:** اعتماد نقطة دخول واحدة (`bot.py`) وحذف `Procfile` أو جعله `web: python bot.py` فقط،
وتوحيد بناء تطبيق Flask في دالة واحدة يستدعيها الاثنان.

#### H4 — CI لا يشغّل ثلث الاختبارات، ولهذا الفشل غير مرئي
`.github/workflows/ci.yml` يسرد 73 ملفًا يدويًا؛ **41 ملفًا غير مشمول** يحتوي **1,429 اختبارًا** (~34% من المجموعة)، منها
`test_deposit*.py`, `test_bsc_deposit_adapter.py`, `test_wallet_ledger_atomicity.py`, `test_admin_task_wizard.py`,
`test_miniapp_auth.py`, `test_social_youtube.py`, `test_task_funding.py`, `test_miniapp_manual_proof_ui.py` …
ولهذا فإن 13 اختبارًا فاشلًا (بما فيها H2) لا يوقف أي PR.

**الإصلاح:** `python -m pytest -q` كاملًا (المجموعة تستغرق ~105 ثانية فقط)، أو على الأقل `--ignore` لقائمة صريحة
مع تعليق يوضح السبب. لا حاجة لقائمة بيضاء يدوية بهذا الحجم.

---

### 🟠 متوسطة

| # | المشكلة | الدليل | الأثر |
|---|---|---|---|
| M1 | `db.register_user` يبتلع `OperationalError` ويعيد `True` كأن التسجيل نجح | `db.py:2631-2636` | فقدان بيانات صامت عند غياب الجدول؛ الكاشف الوحيد سجل `debug` |
| M2 | 24 موضعًا تبتلع `sqlite3.OperationalError` بصمت | `grep -c` | أخطاء مخطط/قاعدة تتحول إلى «لا بيانات» بدل خطأ واضح |
| M3 | `serve_miniapp.py` لا ينفّذ `db.init_db()` أبدًا (فقط `bot.py:1912`) | تجربة على قاعدة جديدة: `count_users()` → `no such table: users` | تشغيل الـ web وحده على قاعدة جديدة = أخطاء 500 غير مفهومة |
| M4 | اعتماديات غير مثبتة الإصدار | `requirements.txt`: `flask`, `waitress`, `python-dotenv` بلا إصدار | بناء غير قابل للتكرار؛ ترقية flask قد تكسر السلوك |
| M5 | تعارض إصدار بايثون | `.python-version` = 3.11، `.replit` = `python-3.12`، CI = 3.11 | سلوك مختلف بين البيئات |
| M6 | `README.md` فارغ (بايت واحد)، لا `LICENSE`، لا `.env.example` | — | 8 متغيرات بيئة (`TELEGRAM_BOT_TOKEN`, `MINI_APP_URL`, `SOCIAL_TOKEN_ENCRYPTION_KEY`, `COINGECKO_API_KEY`, `TASKCOIN_DB_PATH`, `*_PROOF_STORAGE_DIR`, `PORT`, `MINIAPP_AUTH_MAX_AGE`) غير موثقة لأي مشغّل جديد |
| M7 | أرشيفات بناء داخل Git | `task-coin-auto-rate-dev-snapshot.zip` (1.4MB)، `deposit-minimum-repair-patch.zip` | تضخيم المستودع وتكرار كود قديم؛ يجب نقلها إلى إصدارات/تخزين خارجي |
| M8 | `.gitignore` يغطي `deposit_proof_uploads/` فقط | `.gitignore:30` | صور إثبات المهام (`task_proof_uploads/`) قد تُرفع إلى Git — تسريب بيانات مستخدمين |
| M9 | اختبار مكرر شبه حرفي | `test_task_routes.py` ≈ `test_task_routes_orig.py` (فرق 20 سطرًا) | صيانة مضاعفة؛ ينبغي حذف `_orig` |
| M10 | وحدات ضخمة | `admin_control.py` 3,668 / `db.py` 2,823 / `bot.py` 2,356 / `payment_method_admin.py` 1,897 | صعوبة المراجعة والاختبار الموجّه؛ يُستحسن تقسيم `admin_control` حسب الوحدات (settings/tasks/admins/broadcast) |
| M11 | 24 ملاحظة `ruff F` (20 استيرادًا غير مستخدم، 3 متغيرات، f-string بلا متغير) | `ruff check --select F` | فوضى بسيطة + استيرادات توحي بتبعيات غير موجودة |
| M12 | لا قياس تغطية | لا `pytest-cov` | لا نعرف أي المسارات المالية فعلًا مغطاة |

---

### 🟡 منخفضة

- **L1 — `init_data` في الـ query string:** `deposit_routes.py:126` و`social_routes.py:69` يقبلان `initData` كـ parameter،
  ما يعني تسربه إلى سجلات الـ proxy/المتصفح. الأفضل الهيدر فقط (أو تقييد الـ query بمسار OAuth redirect).
- **L2 — صلاحية initData 24 ساعة بدون منع إعادة الاستخدام:** `miniapp_auth.py:36` (`MINIAPP_AUTH_MAX_AGE=86400`).
  مقبول لتطبيق Mini App، لكن تقليلها إلى ~ساعة يقلّل نافذة إعادة التشغيل.
- **L3 — لا `MAX_CONTENT_LENGTH` على تطبيق Flask:** الرفع محمي بقراءة محدودة (`task_proof_storage.MAX_IMAGE_BYTES + 1`)،
  لكن جسم multipart الأكبر يُخزَّن مؤقتًا قبل ذلك. ضبطه يمنح حماية على مستوى الخادم.
- **L4 — لا نقطة `/health` ولا تسجيل منظم (JSON):** المراقبة على WispByte ستعتمد فقط على نجاة العملية.
- **L5 — لا إجراء نسخ احتياطي موثق** لـ `task_coin.db` + `deposit_proof_uploads/` + `task_proof_uploads/`.
- **L6 — تحويلات `float()` للعرض فقط** في `task_routes.py:1298,1687,1791`: لا تمسّ الحساب (الوحدات صحيحة)، لكنها فقدان دقة في الـ JSON.
- **L7 — `test_admin_isolation.py` غير معزول:** يمر منفردًا ويفشل أحيانًا في التشغيل الكامل (حالة/متغير بيئة مشترك).
- **L8 — تحذيرات PTB متكررة:** `per_message=False` في 3 `ConversationHandler` (`bot.py:1927,1996,2021`) — 108 تحذيرًا يطمس التحذيرات الحقيقية.

---

## 5) نقاط القوة (يجب الحفاظ عليها)

1. **أمان الهوية:** التحقق من `initData` مطابق لمواصفة تيليجرام (`HMAC("WebAppData", token)`)، ولا يُعتمد على `user_id` من العميل إطلاقًا.
2. **سلامة الأموال:** وحدات ذرية صحيحة (`asset_units`, `wallet.USDT_DECIMALS`)، معاملات `BEGIN IMMEDIATE`،
   سجل ledger append-only، رفض المعاملات المتداخلة صراحةً، و`CHECK` على العملة.
3. **الأسرار:** كل الأسرار من متغيرات البيئة، توكنات OAuth مشفّرة بـ Fernet، ولا أسرار مكتوبة في الكود
   (الفحص النصي لم يجد أي مفتاح/توكن ثابت).
4. **حدود التحقق:** رفع الصور يُتحقق منه بـ magic bytes وأبعاد وأحجام محدودة، وأسماء الملفات تُولَّد على الخادم.
5. **الاختبارات:** 4,196 اختبارًا ناجحًا بما فيها اختبارات «حدود أمنية» تفحص الكود المصدري لمنع تسريب الأسرار أو الالتفاف على الأذونات.
6. **الرسائل والأخطاء:** رسائل عربية ثابتة للمستخدم، بلا traceback أو تفاصيل داخلية.

---

## 6) خطة إصلاح مقترحة (بالترتيب)

| الأولوية | العمل | الملفات | الجهد |
|---|---|---|---|
| 1 | إصلاح سباق التسجيل (`ON CONFLICT DO NOTHING`) + اختبار خيوط متوازية | `db.py` | صغير |
| 2 | توصيل رفع صورة الإثبات في `tasks.js` | `miniapp/js/tasks.js`, `app.css` | متوسط |
| 3 | توحيد نقطة الدخول وإزالة تعارض `Procfile` | `Procfile`, `serve_miniapp.py`, `bot.py` | صغير |
| 4 | تشغيل كل الاختبارات في CI + إصلاح/تحديث الاختبارات الفاشلة الثلاثة | `.github/workflows/ci.yml`, `test_*` | صغير |
| 5 | إضافة `task_proof_uploads/` و`*.zip` إلى `.gitignore` ونقل الأرشيفات خارج Git | `.gitignore` | صغير |
| 6 | إزالة ابتلاع `OperationalError` في مسار التسجيل + استدعاء `init_db()` في `serve_miniapp.py` | `db.py`, `serve_miniapp.py` | صغير |
| 7 | تثبيت إصدارات `flask`/`waitress`/`python-dotenv` + توحيد إصدار بايثون | `requirements.txt`, `.replit` | صغير |
| 8 | كتابة `README.md` + `.env.example` + `LICENSE` | جذر المستودع | صغير |
| 9 | `ruff --fix --select F` + حذف `test_task_routes_orig.py` | متعدد | صغير |
| 10 | تقسيم `admin_control.py` حسب الوحدات + إضافة `pytest-cov` | `admin_control.py`, CI | متوسط |

**أوامر تحقق سريعة بعد أي تعديل:**

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt ruff
python -m py_compile *.py
ruff check --select F .
python -m pytest -q                     # 4,221 اختبارًا، ~105 ثانية
```

---

## 7) كيف جرى الفحص

```bash
git log --oneline -10 && git status
python -m py_compile *.py
python -m pytest -q --tb=no             # تشغيل كامل (نتيجتان: 15 ثم 14 فشلًا)
ruff check --select F,E9,B,S .
grep -rn "os.environ" --include="*.py" .        # جرد الأسرار
# فحص الأذونات: تحليل AST لكل route للتأكد من _authenticate()
# فحص السباق: 12 خيطًا على db.register_user
# فحص قاعدة جديدة: TASKCOIN_DB_PATH=/tmp/fresh.db → count_users()
```

> ملاحظة: لم يُعدَّل أي ملف إنتاجي في هذا الفحص؛ التقرير وصفي فقط.
