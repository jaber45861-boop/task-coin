# Social Accounts — Developer Setup (OAuth)

> **لا أسرار في هذا الملف ولا في المستودع.** كل القيم الحساسة تُضبط
> كمتغيرات بيئة على بيئة التشغيل فقط (VPS / `.env` محلي خارج Git).

النظام يدعم **خمس منصات** فقط (المرحلة الحالية):

| المزوّد | id المستخدم في النظام | وحدة OAuth | متغيرات البيئة المطلوبة |
|---|---|---|---|
| X (Twitter) | `twitter` | `x_oauth.py` | `X_CLIENT_ID`, `X_CLIENT_SECRET`, `X_REDIRECT_URI` |
| TikTok | `tiktok` | `tiktok_oauth.py` | `TIKTOK_CLIENT_KEY`, `TIKTOK_CLIENT_SECRET`, `TIKTOK_REDIRECT_URI` |
| Instagram | `instagram` | `meta_oauth.py` (مشترك مع Facebook) | `META_APP_ID`, `META_APP_SECRET`, `META_REDIRECT_URI` |
| YouTube | `youtube` | `youtube_oauth.py` (موجود — لم يتغيّر) | `YOUTUBE_CLIENT_ID`, `YOUTUBE_CLIENT_SECRET`, `YOUTUBE_REDIRECT_URI` |
| Facebook | `facebook` | `meta_oauth.py` (مشترك مع Instagram) | `META_APP_ID`, `META_APP_SECRET`, `META_REDIRECT_URI` |

متغيرات مشتركة إلزامية:

| المتغيّر | الوصف |
|---|---|
| `TELEGRAM_BOT_TOKEN` | مصادقة Mini App (initData) — موجود أصلًا |
| `SOCIAL_TOKEN_ENCRYPTION_KEY` | مفتاح Fernet لتشفير التوكنات — توليده:<br>`python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"` |

كل الوحدات تعمل بنمط **fail-closed**: متغيّر ناقص ⇐ الخطأ يذكر
اسم المتغيّر فقط، ولا يُنشأ أي state، ولا تُخزَّن أي توكنات.

## Redirect URI

- المسار الداخلي للـ callback يُبنى من السجل:
  `/api/social/<provider>/callback`
- سجّل **نفس** الـ redirect URI المسجّل في البيئة في إعدادات كل
  منصة مطوّر (مثال: `https://<your-domain>/api/social/twitter/callback`).
- منصة Meta واحدة تخدم `facebook` و`instagram` معًا:
  سجّل كلا المسارين كـ Redirect URI في تطبيق Meta الواحد.

## إعداد كل منصة والصلاحيات المطلوبة

### X (Twitter)
1. أنشئ Project + App على <https://developer.x.com>.
2. فعّل **OAuth 2.0**، النوع *Web App / Confidential Client*.
3. أضف الـ Callback URL، وانسخ Client ID/Secret.
4. الصلاحيات المطلوبة حاليًا: `users.read offline.access`
   (الحد الأدنى للربط + تجديد التوكن).
5. أي صلاحيات أوسع (قراءة تغريدات/متابعات) تحتاج مراجعة X للتطبيق
   — **غير مطلوبة** للربط.

### TikTok
1. أنشئ تطبيقًا على <https://developers.tiktok.com>.
2. فعّل *Login Kit* للويب، وسجّل الـ Redirect URL.
3. الصلاحية: `user.info.basic` فقط.
4. **ملاحظة مهمة:** قيمة `open_id` في TikTok **مقيّدة بتطبيقك** —
   قاعدة البيانات تضمن عدم ربط نفس الحساب لمستخدمَين *داخل نفس
   التطبيق* (وهو ما يعمل النظام عليه).

### Meta (Facebook + Instagram)
1. أنشئ تطبيق Meta واحد (Business type) على
   <https://developers.facebook.com>.
2. فعّل *Facebook Login for Business*، وسجّل كلا الـ Redirect URIs.
3. الصلاحيات: `public_profile` لـ Facebook؛ +
   `pages_show_list instagram_basic` لـ Instagram.
4. **Instagram رسمياً حسابات Professional فقط** (Business/Creator
   مرتبط بصفحة Facebook) — الحساب الشخصي العادي **غير مدعوم**
   وارد الواجهة رسالة `instagram_professional_required` صريحة.
   لا تدّعِ دعم الحسابات الشخصية.
5. قد تحتاج صلاحيات إضافية (مثل `pages_read_user_content`) إلى
   مراجعة تطبيق Meta — لا تُطلب إلا عند إضافة تحقق أوسع مستقبلًا.

### YouTube (موجود — بلا تغيير)
- إعداد Google Cloud OAuth Client + YouTube Data API v3 كما في
  `docs` الأصلية (SA-YT-01): `YOUTUBE_CLIENT_ID/SECRET/REDIRECT_URI`.

## ما لا يفعله النظام (حاليًا)

- لا يعرض أي access/refresh token في أي استجابة API أو سجل تشغيل.
- لا يُجري أي تحقق تلقائي من منصات الخمس (لا API عام لذلك) —
  مهام المنصات الخمس تبقى إثباتًا يدويًا معتمدًا.
- لا يعيد إنشاء أي جدول مالي؛ الربط لا يلمس المحفظة/Ledger إطلاقًا.

## التشغيل محليًا

```bash
python -m venv .venv && .venv/bin/pip install -r requirements.txt
export TELEGRAM_BOT_TOKEN=...            # من BotFather
export SOCIAL_TOKEN_ENCRYPTION_KEY=...   # Fernet key
export YOUTUBE_CLIENT_ID=... YOUTUBE_CLIENT_SECRET=... YOUTUBE_REDIRECT_URI=...
export X_CLIENT_ID=... X_CLIENT_SECRET=... X_REDIRECT_URI=...
export TIKTOK_CLIENT_KEY=... TIKTOK_CLIENT_SECRET=... TIKTOK_REDIRECT_URI=...
export META_APP_ID=... META_APP_SECRET=... META_REDIRECT_URI=...
.venv/bin/python serve_miniapp.py        # http://0.0.0.0:5000
```

بدون بيانات اعتماد منصة تعمل الواجهة بالكامل، وزر الربط يعيد
`503 server_configuration` (رسالة واضحة، بلا تسريب).
