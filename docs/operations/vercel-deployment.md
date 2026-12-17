# نشر واجهة الـ Mini App على Vercel

الواجهة (`miniapp/`) ملفات ثابتة (HTML + CSS + JS) لا تحتاج أي خطوة بناء،
ويصفها `vercel.json` في جذر المستودع:

```json
{ "framework": null, "outputDirectory": "miniapp" }
```

## 1. النشر (أمر واحد من جهازك)

```bash
npm i -g vercel
cd task-coin
vercel login
vercel --prod          # يستخدم vercel.json تلقائيًا
```

أو من لوحة Vercel: **Add New → Project → Import Git Repository**، اختر
`jaber45861-boop/task-coin`، ثم:

| الإعداد | القيمة |
|---|---|
| Framework Preset | `Other` |
| Root Directory | `./` |
| Build Command | (اتركه فارغًا) |
| Output Directory | `miniapp` |

## 2. ربط الـ API بالخادم (مهم)

الواجهة تنادي مسارات نسبية (`/api/tasks`, `/api/withdrawal`,
`/api/deposit`, `/api/social/...`) وهي تعمل على خادم Flask/Waitress
(`bot.py` أو `serve_miniapp.py`)، **وليس** على Vercel. لذلك بعد النشر
أضف إعادة توجيه في `vercel.json` إلى عنوان الخادم الحقيقي:

```json
"rewrites": [
  { "source": "/api/:path*", "destination": "https://YOUR-BACKEND-HOST/api/:path*" }
]
```

ثم `vercel --prod` مرة أخرى.

بدون هذه الخطوة تُعرض الواجهة كاملة لكن كل نداء API يعيد 404 من Vercel.

## 3. المصادقة

كل طلب API يحمل هيدر `X-Telegram-Init-Data` الذي يولّده تيليجرام داخل
الـ Mini App فقط. فتح رابط Vercel في متصفح عادي يعرض الهيكل والتصميم،
لكن الطلبات تُرجع `401` («افتح التطبيق من تيليجرام أولاً») — وهذا سلوك
مقصود وليس خطأً في النشر.

## 4. تحديث `MINI_APP_URL`

بعد أن يصبح رابط Vercel جاهزًا، اضبط متغير البيئة على خادم البوت:

```bash
MINI_APP_URL=https://<project>.vercel.app
```

القيمة يجب أن تكون HTTPS (يفحصها `config.get_mini_app_url`)، وبها يضبط
البوت زر القائمة الرسمي على هذا الرابط.
