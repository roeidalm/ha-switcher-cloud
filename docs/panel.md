# לוח Switcher, שליטה קולית ושימוש ברכב

## פתיחת הלוח

1. לאחר [התקנת הרכיב](../README.md) והגדרת החשבון בוחרים **Switcher** בסרגל הצד של Home Assistant. הלוח זמין למנהלי המערכת בממשק הדפדפן ובאפליקציית Companion. אם הלוח חסר אחרי עדכון, מרעננים את הדף ובודקים שהרכיב נטען ושהלוח גלוי בהגדרות סרגל הצד.
2. בוחרים מכשיר וערוץ. כשמוגדרים כמה חשבונות, המספר ליד השם עוזר להבדיל ביניהם. מוצגים מקור המצב האחרון, הרשאת בעלים או שיתוף, וקושחה כשיש מידע. מקור מקומי מתייחס לקריאת המצב האחרונה בלבד. מזג האוויר מגיע מישות מזג אוויר שכבר מוגדרת בבית. אפשר לבחור בין כמה תחנות זמינות.
3. בוחרים טווח זמן לגרף ולרשימת הפעילות. לוחצים על עמודה כדי לראות צריכה, זמן צריכה ועלות לאותו יום או חודש. לחישוב עלות שומרים תעריף בשקלים לקוט״ש בהגדרות הרכיב. [פירוט החישוב והמגבלות](history.md).

פתיחת הלוח, רענון ובחירת תאריך קוראים נתוני מערכת והיסטוריה קיימים. פעולות אלו אינן בודקות את תיבת ההזמנות ואינן שולחות פקודה למכשיר. הרכיב ממשיך בסנכרון הרגיל שהוגדר עבורו.

## אישור פקודות בלוח

כפתורים זמינים כשקיימת ישות מתאימה ופעילה בחשבון ובערוץ שנבחרו. הפעולות תלויות בדגם וכוללות הפעלה וכיבוי, הפעלה לזמן קצוב במתגים נתמכים, פתיחה, עצירה וסגירה של תריס וקביעת אחוז פתיחה. במזגן עם Breeze המצב מבוסס על דיווח בקר האינפרה־אדום. אין אישור מהמזגן עצמו שקלט את השידור.

לחיצה ראשונה מציגה את הפעולה, שם המכשיר, הדגם ומזהה הישות. רק **אישור ושליחה** מאפשר ללוח להמשיך. אם פרטי היעד השתנו בבדיקה החוזרת, הלוח מבטל את השליחה. אם אין ודאות שהפעולה הצליחה, בודקים את מצב המכשיר לפני ניסיון נוסף. למי שעדיין אין רשות להפעיל מכשיר משותף, מומלץ להסתפק בצפייה.

## CarPlay

CarPlay מציג ישויות נבחרות של Home Assistant בממשק משלו. דרושים רכב תואם, אייפון עם iOS 16.4 ומעלה ו־Companion שמחובר לשרת הנכון גם מחוץ לבית. [דרישות וסוגי ישויות נתמכים](https://companion.home-assistant.io/docs/carplay/).

1. בזמן חניה פותחים באייפון את **Settings → Companion app → CarPlay**.
2. תחת **Quick access** בוחרים **Add item → Entity**. בוחרים ישות שמותר לשלוט בה, לדוגמה תאורה. בודקים את שם השרת ואת הערוץ. יש תמיכה ב־`light`, ב־`switch`, ב־`cover` וב־`climate`. ישויות `water_heater` וחיישני חשמל אינם מופיעים ברשימת הסוגים הנתמכים של Apple CarPlay ב־Companion.
3. עורכים את הפריט, מפעילים **Require confirmation** אם זמין ושומרים. מיזוג אוויר פותח מסך שליטה משלו. להסרת קיצור מחליקים אותו שמאלה באייפון. [הגדרת CarPlay](https://companion.home-assistant.io/docs/carplay/configuration/) · [התנהגות הכפתורים](https://companion.home-assistant.io/docs/carplay/controls/).

## עוזרים קוליים

לוח Switcher אינו משַנה הגדרות חשיפה. ברירת המחדל של Assist עשויה לחשוף אוטומטית ישויות חדשות, לרבות מתגים ומחממי מים. בדקו כל ישות של מכשיר משותף ואת כל העוזרים המחוברים. הגדרת אישור בלוח חלה רק על לחיצות בלוח.

1. כמנהלי מערכת נכנסים ל־**Settings → Voice assistants**. בוחרים במספר הישויות החשופות בכרטיס של העוזר הרצוי כדי לבדוק מה זמין לו.
2. מסירים חשיפה של כל ישות שאין כוונה לאפשר בה שליטה קולית. אם למכשיר יש כמה ישויות שליטה, בודקים את כולן בנפרד.
3. להוספת ישות מורשית בוחרים **Expose entities**, מסמנים את הישות ואת העוזר הרצוי ושומרים. אפשר להתחיל בשאלה על מצב תאורה. ל־Alexa ול־Google Home נדרשים חיבורים והגדרות נפרדים.

בדקו גם את הרשאות הכלים של סוכני שיחה מתקדמים. סוכן עם ערכת הכלים המלאה של Home Assistant עשוי להגיע גם לישויות שהוסרו מהחשיפה. [הנחיות החשיפה הרשמיות](https://www.home-assistant.io/voice_control/voice_remote_expose_devices/).

## English quick guide

Open **Switcher** in the HA sidebar as an administrator. Choose an account's device and circuit, then select a time period and a chart bar. [History and cost details](history.md) explain coverage, tariffs and missing data. The panel uses cached weather entities, device state and Recorder. It does not fetch invitations. Commands require a separate confirmation and a fresh check of the cached entity binding.

The panel's confirmation applies only to its own buttons. For [CarPlay](https://companion.home-assistant.io/docs/carplay/configuration/), open **Settings → Companion app → CarPlay** on iPhone, add an authorized entity under **Quick access** and enable confirmation where available. For [voice control](https://www.home-assistant.io/voice_control/voice_remote_expose_devices/), review each assistant's exposed entities in **Settings → Voice assistants**. Assist can expose new devices by default. Review every control entity of shared devices, including switches and water heaters. Keep any device you lack permission to operate out of shortcuts and voice control.

## בחירת ישות וחשיפה מתוך הרכיב

בוחרים **הגדרה ← CarPlay ועוזרים קוליים**. במסך מופיעים מזהי הישויות המתאימות לחשבון ולערוץ. ב־CarPlay מוסיפים ידנית את הישות למועדפים ב־Companion. סוגי הישויות הנתמכים מפורטים למעלה. בדוד בוחרים במתג לרכב. ישות מחמם המים נפרדת.

לשליטה קולית בוחרים ישות ועוזר. המסך מציג חשיפה והסתרה שהוגדרו במפורש. עוזר שאינו מופיע באחת הרשימות משתמש בברירת המחדל של המערכת. פתיחת המסך אינה משנה את החשיפה. לאחר אישור, השינוי חל רק על הישות והעוזר שנבחרו. הסתרת המתג לבדה לא מסתירה ישות נוספת של אותו מכשיר. חיבור Google Assistant או Alexa דרך Home Assistant Cloud והתקנת Companion ברכב נשארים באחריות המשתמש.
