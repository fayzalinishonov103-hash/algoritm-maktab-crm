import os
from datetime import timedelta
try:
    from dotenv import load_dotenv
except ImportError:
    def load_dotenv(path=".env"):
        if not os.path.exists(path):
            return
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))

load_dotenv()

class Config:
    # Flask
    SECRET_KEY = os.getenv('SECRET_KEY', 'dev-secret-change-in-production')
    DEBUG = os.getenv('FLASK_DEBUG', '0') == '1'
    HOST = os.getenv('FLASK_HOST', '0.0.0.0' if os.getenv('PORT') else '127.0.0.1')
    PORT = int(os.getenv('PORT', os.getenv('FLASK_PORT', '5000')))

    # Database
    DB_ENGINE = os.getenv('DB_ENGINE', 'auto')  # 'auto', 'mysql', or 'sqlite'
    SQLITE_PATH = os.getenv('SQLITE_PATH', os.path.join(os.path.dirname(__file__), 'algoritm_maktab.db'))
    DB_HOST = os.getenv('DB_HOST', '127.0.0.1')
    DB_PORT = int(os.getenv('DB_PORT', '3306'))
    DB_USER = os.getenv('DB_USER', 'root')
    DB_PASSWORD = os.getenv('DB_PASSWORD', '')
    DB_NAME = os.getenv('DB_NAME', 'algoritm_maktab')

    DB_CONFIG = {
        'host': DB_HOST,
        'port': DB_PORT,
        'user': DB_USER,
        'password': DB_PASSWORD,
        'database': DB_NAME,
        'charset': 'utf8mb4',
        'autocommit': True,
    }

    # School Info
    SCHOOL_NAME = os.getenv('SCHOOL_NAME', 'EduForce')
    SCHOOL_SUBTITLE = os.getenv('SCHOOL_SUBTITLE', 'O\'quv markazi boshqaruvi')
    SCHOOL_PHONE = os.getenv('SCHOOL_PHONE', '+998 71 200 00 00')
    SCHOOL_ADDRESS = os.getenv('SCHOOL_ADDRESS', 'Toshkent sh.')
    SCHOOL_EMAIL = os.getenv('SCHOOL_EMAIL', '')
    SCHOOL_LOGO = os.getenv('SCHOOL_LOGO', '/static/img/logo.png')
    # Chek raqami boshidagi qisqa nom (masalan ALG-261222-0A1B2C)
    RECEIPT_PREFIX = (os.getenv('RECEIPT_PREFIX', 'EF').strip().upper() or 'EF')[:6]

    # Telegram
    TELEGRAM_BOT_TOKEN = os.getenv('TELEGRAM_BOT_TOKEN', '')
    TELEGRAM_CHAT_ID = os.getenv('TELEGRAM_CHAT_ID', '')
    TELEGRAM_ADMIN_IDS = [int(x) for x in os.getenv('TELEGRAM_ADMIN_IDS', '').split(',') if x.strip().isdigit()]

    # AI Agent
    AI_ENABLED = os.getenv('AI_ENABLED', '1') == '1'
    AI_AUTO_REMINDERS = os.getenv('AI_AUTO_REMINDERS', '1') == '1'
    AI_LEAD_ANALYSIS = os.getenv('AI_LEAD_ANALYSIS', '1') == '1'
    AI_REPORT_GENERATION = os.getenv('AI_REPORT_GENERATION', '1') == '1'
    AI_EXPLAIN_MODE = os.getenv('AI_EXPLAIN_MODE', '1') == '1'

    GROQ_API_KEY = os.getenv('GROQ_API_KEY', '')
    GROQ_MODEL = os.getenv('GROQ_MODEL', 'llama3-70b-8192')

    OPENROUTER_API_KEY = os.getenv('OPENROUTER_API_KEY', '')
    OPENROUTER_MODEL = os.getenv('OPENROUTER_MODEL', 'meta-llama/llama-3-70b-instruct:free')

    OLLAMA_HOST = os.getenv('OLLAMA_HOST', 'http://localhost:11434')
    OLLAMA_MODEL = os.getenv('OLLAMA_MODEL', 'llama3')

    # Excel Import
    IMPORT_DEFAULT_BRANCH = int(os.getenv('IMPORT_DEFAULT_BRANCH', '1'))
    IMPORT_DEFAULT_COURSE = int(os.getenv('IMPORT_DEFAULT_COURSE', '1'))
    IMPORT_SKIP_DUPLICATES = os.getenv('IMPORT_SKIP_DUPLICATES', '1') == '1'

    # Backup
    BACKUP_AUTO = os.getenv('BACKUP_AUTO', '1') == '1'
    BACKUP_TIME = os.getenv('BACKUP_TIME', '22:00')
    BACKUP_KEEP_DAYS = int(os.getenv('BACKUP_KEEP_DAYS', '30'))

    # Security
    SESSION_LIFETIME = timedelta(hours=int(os.getenv('SESSION_LIFETIME_HOURS', '12')))
    MAX_LOGIN_ATTEMPTS = int(os.getenv('MAX_LOGIN_ATTEMPTS', '5'))
    LOGIN_LOCKOUT_MINUTES = int(os.getenv('LOGIN_LOCKOUT_MINUTES', '15'))
    # Yangi bazada admin paroli (bo'sh bo'lsa tasodifiy parol yaratilib, logga chiqariladi)
    ADMIN_PASSWORD = os.getenv('ADMIN_PASSWORD', '')
    # Faqat lokal demo/taqdimot uchun: admin123, manager123 ... parollari bilan to'ldirish
    SEED_DEMO_PASSWORDS = os.getenv('SEED_DEMO_PASSWORDS', '0') == '1'
    # Birinchi kirishda parolni almashtirishni talab qilish. Faqat namoyish saytida 0 qilinadi.
    FORCE_PASSWORD_CHANGE = os.getenv('FORCE_PASSWORD_CHANGE', '1') != '0'

    # Ko'p markazli (oylik obuna) rejim. 0 bo'lsa sayt avvalgidek bitta markaz uchun ishlaydi.
    MULTI_TENANT = os.getenv('MULTI_TENANT', '0') == '1'
    # Markaz manzili: markaz1.BASE_DOMAIN (DNS'da *.BASE_DOMAIN kerak) yoki doim ishlaydigan /m/markaz1
    BASE_DOMAIN = os.getenv('BASE_DOMAIN', '').strip().lower().lstrip('.')
    # SQLite'da har markaz bazasi shu papkada <manzil>.db bo'ladi (doimiy diskda bo'lishi shart)
    TENANT_DATA_DIR = os.getenv('TENANT_DATA_DIR', os.path.join(os.path.dirname(__file__), 'markazlar'))
    # MySQL'da har markazga alohida baza: <prefiks><manzil>, masalan alg_markaz1
    TENANT_DB_PREFIX = os.getenv('TENANT_DB_PREFIX', 'alg_')
    PLATFORM_DB_NAME = os.getenv('PLATFORM_DB_NAME', 'algoritm_platforma')
    # Egasining paneli (/platform): login va parol faqat .env / Render panelida
    PLATFORM_ADMIN_USER = os.getenv('PLATFORM_ADMIN_USER', 'egasi')
    PLATFORM_ADMIN_PASSWORD = os.getenv('PLATFORM_ADMIN_PASSWORD', '')
    # Obuna muddati tugashi va qarzdorlar haqida kunlik xabar shu chatga (markaz xabarlari emas)
    # Mahsulot nomi (tanishtiruv sahifasida, markaz nomidan alohida)
    PRODUCT_NAME = os.getenv('PRODUCT_NAME', 'EduForce')
    # Mijoz obuna sahifasida ko'radigan to'lov/aloqa ma'lumoti (telefon, Telegram)
    PLATFORM_CONTACT = os.getenv('PLATFORM_CONTACT', '')
    PLATFORM_TELEGRAM_CHAT_ID = os.getenv('PLATFORM_TELEGRAM_CHAT_ID', '')
    # Obuna qoidalari (kunlarda)
    TRIAL_DAYS = int(os.getenv('TRIAL_DAYS', '14'))
    REMIND_DAYS = [int(x) for x in os.getenv('REMIND_DAYS', '7,3,1').split(',') if x.strip().isdigit()]
    GRACE_DAYS = int(os.getenv('GRACE_DAYS', '7'))          # tugagach shu kungacha hammasi ishlaydi
    READONLY_DAYS = int(os.getenv('READONLY_DAYS', '30'))    # shu kungacha faqat ko'rish, keyin yopiladi
    DELETE_WARN_DAYS = int(os.getenv('DELETE_WARN_DAYS', '90'))
    YEARLY_FREE_MONTHS = int(os.getenv('YEARLY_FREE_MONTHS', '2'))  # 12 oy to'lasa, shuncha oy bepul

    # Pagination
    PER_PAGE = 25

    # Upload
    UPLOAD_FOLDER = os.path.join(os.path.dirname(__file__), 'uploads')
    MAX_CONTENT_LENGTH = 16 * 1024 * 1024  # 16MB

    # Roles
    ROLES = ['admin', 'manager', 'teacher', 'accountant', 'receptionist']
    ROLE_NAMES = {
        'admin': 'Direktor / Admin',
        'manager': 'Filial Menejeri',
        'teacher': 'O\'qituvchi',
        'accountant': 'Buxgalter',
        'receptionist': 'Registratura',
    }

    # Branch access: role -> allowed branches (None = all)
    ROLE_BRANCH_ACCESS = {
        'admin': None,
        'manager': 'own',  # o'z filiali
        'teacher': 'own_groups',
        'accountant': None,
        'receptionist': 'own',
    }

    # Lead statuses
    LEAD_STATUSES = ['yangi', 'qabul_qilindi', 'sinov_darsi', 'yozildi', 'rad_etdi', 'kutilmoqda']
    LEAD_SOURCES = ['sayt', 'instagram', 'telegram', 'tanishlar', 'reklama', 'yandex', 'google', 'boshqa']

    # Payment methods
    PAYMENT_METHODS = ['naqd', 'karta', 'click', 'payme', 'uzum', 'bank', 'boshqa']

    # Attendance statuses
    ATTENDANCE_STATUSES = ['keldi', 'kelmadi', 'sababli', 'kechikdi']

    # Grade types
    GRADE_TYPES = ['uy_vazifa', 'nazorat', 'imtihon', 'sinov', 'loyiha']

    # Expense categories
    EXPENSE_CATEGORIES = ['ijara', 'kommunal', 'ish_haqi', 'oshxona', 'transport', 'darsliklar', 'reklama', 'jihozlar', 'kanchovoy', 'boshqa']

config = Config()