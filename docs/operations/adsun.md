# إعلانات Adsun — الإعداد والتشغيل

بطاقة «شاهد إعلان واربح» في صفحة المهام تعمل بأحد مسارين:

1. **داخل الـ Mini App (Adsun SDK)** — عند ضبط `ADSUN_MINIAPP_BLOCK_ID`.
2. **رسالة من البوت** (`/advbot`) — عند عدم ضبطه، وهو السلوك السابق.

في المسارين لا يُضاف أي رصيد إلا عبر **Reward URL** الذي يستدعيه خادم Adsun.
المتصفح لا يستطيع إضافة رصيد.

## 1. متغيرات البيئة (على خادم البوت فقط)

| المتغير | مطلوب لـ | الوصف |
|---|---|---|
| `ADSUN_REWARD_SECRET` | المسارين | سر عشوائي طويل يُضاف إلى Reward URL |
| `ADSUN_REWARD_AMOUNT` | المسارين | مكافأة المشاهدة بالـ USDT، مثل `0.05` |
| `ADSUN_MINIAPP_BLOCK_ID` | المسار الأول | رقم بلوك Reward للـ Mini App (أرقام فقط) |
| `ADSUN_BOT_BLOCK_ID` | المسار الثاني | رقم بلوك البوت (أرقام فقط) |
| `ADSUN_API_TOKEN` | المسار الثاني | توكن الناشر لـ `/advbot` |

توليد السر:

```bash
python3 -c "import secrets; print(secrets.token_urlsafe(32))"
```

لا تضع هذه القيم في المستودع.

## 2. إعدادات لوحة Adsun

1. **Platforms → Create platform → Telegram Mini App**
   - **Web app URL**: رابط الواجهة كما يفتحها المستخدم (نطاق `MINI_APP_URL`).
     الإعلانات تُعرض على هذا النطاق فقط، **ولا يمكن تعديله بعد الإنشاء**.
   - **Bot ID**: الأرقام التي قبل `:` في توكن البوت (وليس التوكن نفسه)،
     ولا يمكن تعديله أيضًا.
2. أنشئ بلوك **Reward** وضع رقمه في `ADSUN_MINIAPP_BLOCK_ID`. لا تظهر
   إعلانات حقيقية حتى تنتهي مراجعة Adsun ويصبح البلوك **Active**.
3. في **Block → Edit → Reward URL**:

   ```text
   https://<DOMAIN>/api/adsun/reward?key=<ADSUN_REWARD_SECRET>&userid=[userId]&block=[blockId]&timestamp=[timestamp]
   ```

   - `timestamp=[timestamp]` إلزامي: بدونه يُرفض الطلب.
   - `<DOMAIN>` هو خادم Flask مباشرة (وليس Vercel) حتى لا يُسجَّل السر هناك.
   - نفس الرابط يصلح لبلوك البوت.

## 3. عزل الـ SDK

الـ SDK يرسل `initData` كاملًا إلى Adsun، وفيه `hash` يكفي للتصرف باسم
المستخدم (مثل إنشاء طلب سحب) لمدة 24 ساعة افتراضيًا. لذلك:

- يعمل داخل `/api/adsun/frame`: إطار `sandbox="allow-scripts"` بأصل معزول،
  لا يصل إلى صفحة التطبيق ولا إلى تخزينها.
- يصله `initData` **بدون `hash`** (ويبقى `signature` الذي تتحقق به Adsun).
- سياسة CSP لصفحة التطبيق لا تسمح بأي نطاق تابع لـ Adsun.

لا تضف `allow-same-origin` للإطار، ولا تحمّل الـ SDK في `index.html`.

## 4. الاختبار بعد النشر (داخل تيليجرام)

- اضغط «شاهد إعلان»، شاهد حتى النهاية، وانتظر «تم تأكيد المكافأة».
- **لم يُختبر هذا مع Adsun الحقيقية:** طلبات الإطار المعزول تصل بـ
  `Origin: null`، وبيانات المستخدم فيها بلا `hash`. إذا ظهر «تعذر تشغيل
  الإعلان» دائمًا فراجع **Block → SDK health** في اللوحة (مثلًا
  `Wrong referer` أو `Bad init data`) وتواصل مع دعم Adsun.
- للرجوع مؤقتًا إلى رسالة البوت احذف `ADSUN_MINIAPP_BLOCK_ID`. وثائق Adsun
  لا تذكر صراحةً أن إعلانات البوت تستدعي Reward URL، فتحقق من وصول المكافأة.
- وضع `debug` في الـ SDK لا يستدعي Reward URL أبدًا، والتطبيق لا يستخدمه.

## 5. السجلات

السر موجود داخل رابط Reward URL. تطبيق Python لا يسجّله، لكن Nginx يسجّل
الرابط كاملًا افتراضيًا: أوقف `access_log` لمسار `/api/adsun/reward`
(الخطوة 10 في `vps-production-deployment-prompt.md`). إذا تسرّب السر فغيّره
في البيئة وفي اللوحة معًا.
