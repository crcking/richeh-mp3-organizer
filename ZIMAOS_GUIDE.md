# دليل تنصيب وتشغيل Richeh MP3 Organizer على ZimaOS

يمكنك تشغيل التطبيق مباشرة باستخدام الصورة الجاهزة من GitHub Container Registry بدون أي بناء يدوي:

```text
ghcr.io/crcking/richeh-mp3-organizer:latest
```

---

## 1. تجهيز المجلدات والصلاحيات على ZimaOS

```bash
sudo mkdir -p \
  /DATA/AppData/richeh-mp3-organizer/config \
  /DATA/AppData/richeh-mp3-organizer/data/inbox \
  /DATA/AppData/richeh-mp3-organizer/data/processing \
  /DATA/AppData/richeh-mp3-organizer/data/done \
  /DATA/AppData/richeh-mp3-organizer/data/review \
  /DATA/AppData/richeh-mp3-organizer/data/duplicates

sudo chown -R 999:1000 /DATA/AppData/richeh-mp3-organizer/config /DATA/AppData/richeh-mp3-organizer/data
```

---

## 2. التشغيل عبر Docker Compose

```bash
curl -fsSLO https://raw.githubusercontent.com/crcking/richeh-mp3-organizer/main/zimaos-compose.yml
docker compose -f zimaos-compose.yml pull
docker compose -f zimaos-compose.yml up -d
```

افتح الواجهة من المتصفح:

```text
http://<ZIMAOS_IP>:8787
```

---

## 3. ربط مكتبة الموسيقى ومراقبة عدة مجلدات

في [zimaos-compose.yml](./zimaos-compose.yml)، أضف أي مجلدات تريد استخدامها تحت `volumes:`، مثال:

```yaml
volumes:
  - /DATA/AppData/richeh-mp3-organizer/config:/config
  - /DATA/AppData/richeh-mp3-organizer/data:/data
  # اختياري: توجيه مجلد الأغاني الجاهزة مباشرة إلى مجلد الموسيقى
  - /DATA/.media/HDD/media/music/MP3-Organizer:/data/done
  # اختياري: مجلدات إضافية للمراقبة من داخل الواجهة
  - /DATA/.media/HDD/media/music:/watch/hdd_music
  - /DATA/.media/HDD/media/downloads:/watch/hdd_downloads
```

ثم أعد تشغيل الحاوية:

```bash
docker compose -f zimaos-compose.yml up -d
```

---

## 4. الإعداد من داخل الواجهة (تبويب الإعدادات والأدوات)

- **Gemini API (اختياري):** الصق المفتاح ← اضغط **جلب النماذج** أو **اختبار الاتصال** ← فعّل الخيار ← حفظ.
- **بوت تيليجرام + `yt-dlp` (اختياري):** الصق التوكن ← أرسل `/start` للبوت لمعرفة معرّفك ← ضعه في `TELEGRAM_ALLOWED_USERS` لحماية البوت. يمكنك رفع `cookies.txt` وتحديث `yt-dlp` من نفس التبويب (يُحفظ التحديث داخل `/config/py_packages`).
- **تحديث Plex تلقائياً (اختياري):** أدخل عنوان السيرفر (مثل `http://<ZIMAOS_IP>:32400`) و`X-Plex-Token` ← اضغط **جلب المكتبات** ← اختر مكتبة الموسيقى وأدخل مسار الفحص الجزئي (مثل `/data/music/MP3-Organizer`) ← فعّل الخيار ← حفظ.

> **نصيحة لـ Plex:** من إعدادات مكتبة الموسيقى ← **Edit Library → Advanced**، فعّل **Prefer local metadata** لعرض الأسماء العربية والأغلفة المدمجة بدقة عالية.
