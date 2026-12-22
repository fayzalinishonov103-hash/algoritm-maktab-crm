import secrets

from werkzeug.security import check_password_hash, generate_password_hash

from config import config
from db import query, execute, is_sqlite

# Faqat lokal demo uchun (SEED_DEMO_PASSWORDS=1). Aks holda tasodifiy parollar yaratiladi.
DEMO_PASSWORDS = {
    "admin": "admin123",
    "manager": "manager123",
    "teacher": "teacher123",
    "buxgalter": "bux123",
    "qabul": "qabul123",
}

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS branches (
    id INT AUTO_INCREMENT PRIMARY KEY,
    name VARCHAR(120) NOT NULL,
    address VARCHAR(255) DEFAULT '',
    phone VARCHAR(40) DEFAULT '',
    is_active TINYINT(1) NOT NULL DEFAULT 1,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS rooms (
    id INT AUTO_INCREMENT PRIMARY KEY,
    branch_id INT NULL,
    name VARCHAR(80) NOT NULL,
    capacity INT NOT NULL DEFAULT 16,
    is_active TINYINT(1) NOT NULL DEFAULT 1,
    FOREIGN KEY (branch_id) REFERENCES branches(id) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS teachers (
    id INT AUTO_INCREMENT PRIMARY KEY,
    full_name VARCHAR(150) NOT NULL,
    phone VARCHAR(40) DEFAULT '',
    specialty VARCHAR(120) DEFAULT '',
    bio TEXT,
    salary_percent DECIMAL(5,2) NOT NULL DEFAULT 40.00,
    hourly_rate DECIMAL(12,2) NOT NULL DEFAULT 0.00,
    is_active TINYINT(1) NOT NULL DEFAULT 1,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS users (
    id INT AUTO_INCREMENT PRIMARY KEY,
    username VARCHAR(80) NOT NULL UNIQUE,
    password_hash VARCHAR(255) NOT NULL,
    full_name VARCHAR(150) NOT NULL,
    role VARCHAR(30) NOT NULL DEFAULT 'receptionist',
    phone VARCHAR(40) DEFAULT '',
    branch_id INT NULL,
    teacher_id INT NULL,
    is_active TINYINT(1) NOT NULL DEFAULT 1,
    failed_attempts INT NOT NULL DEFAULT 0,
    locked_until DATETIME NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (branch_id) REFERENCES branches(id) ON DELETE SET NULL,
    FOREIGN KEY (teacher_id) REFERENCES teachers(id) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS courses (
    id INT AUTO_INCREMENT PRIMARY KEY,
    name VARCHAR(150) NOT NULL,
    code VARCHAR(30) DEFAULT '',
    duration_months INT NOT NULL DEFAULT 6,
    monthly_fee DECIMAL(12,2) NOT NULL DEFAULT 0.00,
    description TEXT,
    is_active TINYINT(1) NOT NULL DEFAULT 1,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS study_groups (
    id INT AUTO_INCREMENT PRIMARY KEY,
    name VARCHAR(120) NOT NULL,
    course_id INT NOT NULL,
    teacher_id INT NULL,
    branch_id INT NULL,
    room_id INT NULL,
    schedule_days VARCHAR(60) DEFAULT 'Du-Chor-Ju',
    schedule_time VARCHAR(40) DEFAULT '14:00 - 16:00',
    start_date DATE NULL,
    end_date DATE NULL,
    max_students INT NOT NULL DEFAULT 16,
    status VARCHAR(30) NOT NULL DEFAULT 'active',
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (course_id) REFERENCES courses(id) ON DELETE CASCADE,
    FOREIGN KEY (teacher_id) REFERENCES teachers(id) ON DELETE SET NULL,
    FOREIGN KEY (branch_id) REFERENCES branches(id) ON DELETE SET NULL,
    FOREIGN KEY (room_id) REFERENCES rooms(id) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS students (
    id INT AUTO_INCREMENT PRIMARY KEY,
    full_name VARCHAR(150) NOT NULL,
    phone VARCHAR(40) NOT NULL,
    parent_name VARCHAR(150) DEFAULT '',
    parent_phone VARCHAR(40) DEFAULT '',
    birth_date DATE NULL,
    address VARCHAR(255) DEFAULT '',
    branch_id INT NULL,
    balance DECIMAL(12,2) NOT NULL DEFAULT 0.00,
    meal_fee DECIMAL(12,2) NOT NULL DEFAULT 0.00,
    transport_fee DECIMAL(12,2) NOT NULL DEFAULT 0.00,
    family_discount_pct DECIMAL(5,2) NOT NULL DEFAULT 0.00,
    notes TEXT,
    status VARCHAR(30) NOT NULL DEFAULT 'active',
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (branch_id) REFERENCES branches(id) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS enrollments (
    id INT AUTO_INCREMENT PRIMARY KEY,
    student_id INT NOT NULL,
    group_id INT NOT NULL,
    enrolled_at DATE NOT NULL,
    monthly_fee DECIMAL(12,2) NOT NULL DEFAULT 0.00,
    discount_percent DECIMAL(5,2) NOT NULL DEFAULT 0.00,
    status VARCHAR(30) NOT NULL DEFAULT 'active',
    note VARCHAR(255) DEFAULT '',
    UNIQUE KEY uniq_student_group (student_id, group_id),
    FOREIGN KEY (student_id) REFERENCES students(id) ON DELETE CASCADE,
    FOREIGN KEY (group_id) REFERENCES study_groups(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS attendance (
    id INT AUTO_INCREMENT PRIMARY KEY,
    student_id INT NOT NULL,
    group_id INT NOT NULL,
    lesson_date DATE NOT NULL,
    status VARCHAR(20) NOT NULL DEFAULT 'keldi',
    note VARCHAR(255) DEFAULT '',
    marked_by INT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    UNIQUE KEY uniq_att (student_id, group_id, lesson_date),
    FOREIGN KEY (student_id) REFERENCES students(id) ON DELETE CASCADE,
    FOREIGN KEY (group_id) REFERENCES study_groups(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS grades (
    id INT AUTO_INCREMENT PRIMARY KEY,
    student_id INT NOT NULL,
    group_id INT NOT NULL,
    grade_type VARCHAR(30) NOT NULL DEFAULT 'nazorat',
    title VARCHAR(150) NOT NULL,
    score DECIMAL(6,2) NOT NULL DEFAULT 0.00,
    max_score DECIMAL(6,2) NOT NULL DEFAULT 100.00,
    grade_date DATE NOT NULL,
    comment VARCHAR(255) DEFAULT '',
    graded_by INT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (student_id) REFERENCES students(id) ON DELETE CASCADE,
    FOREIGN KEY (group_id) REFERENCES study_groups(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS payments (
    id INT AUTO_INCREMENT PRIMARY KEY,
    student_id INT NOT NULL,
    group_id INT NULL,
    amount DECIMAL(12,2) NOT NULL,
    method VARCHAR(30) NOT NULL DEFAULT 'naqd',
    payment_date DATE NOT NULL,
    receipt_no VARCHAR(40) DEFAULT '',
    note VARCHAR(255) DEFAULT '',
    is_refund TINYINT(1) NOT NULL DEFAULT 0,
    created_by INT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (student_id) REFERENCES students(id) ON DELETE CASCADE,
    FOREIGN KEY (group_id) REFERENCES study_groups(id) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS expenses (
    id INT AUTO_INCREMENT PRIMARY KEY,
    branch_id INT NULL,
    category VARCHAR(40) NOT NULL DEFAULT 'boshqa',
    amount DECIMAL(12,2) NOT NULL,
    expense_date DATE NOT NULL,
    description VARCHAR(255) DEFAULT '',
    created_by INT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (branch_id) REFERENCES branches(id) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS teacher_payouts (
    id INT AUTO_INCREMENT PRIMARY KEY,
    teacher_id INT NOT NULL,
    amount DECIMAL(12,2) NOT NULL,
    payout_date DATE NOT NULL,
    period_month VARCHAR(20) DEFAULT '',
    note VARCHAR(255) DEFAULT '',
    created_by INT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (teacher_id) REFERENCES teachers(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS schedule (
    id INT AUTO_INCREMENT PRIMARY KEY,
    group_id INT NOT NULL,
    day_of_week TINYINT NOT NULL,
    start_time VARCHAR(10) NOT NULL,
    end_time VARCHAR(10) NOT NULL,
    room_id INT NULL,
    FOREIGN KEY (group_id) REFERENCES study_groups(id) ON DELETE CASCADE,
    FOREIGN KEY (room_id) REFERENCES rooms(id) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS leads (
    id INT AUTO_INCREMENT PRIMARY KEY,
    full_name VARCHAR(150) NOT NULL,
    phone VARCHAR(40) NOT NULL,
    course_id INT NULL,
    branch_id INT NULL,
    source VARCHAR(40) NOT NULL DEFAULT 'sayt',
    status VARCHAR(30) NOT NULL DEFAULT 'yangi',
    note TEXT,
    ai_score INT NULL,
    assigned_to INT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    FOREIGN KEY (course_id) REFERENCES courses(id) ON DELETE SET NULL,
    FOREIGN KEY (branch_id) REFERENCES branches(id) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS cash_closings (
    id INT AUTO_INCREMENT PRIMARY KEY,
    closing_date DATE NOT NULL,
    branch_id INT NULL,
    total_in DECIMAL(12,2) NOT NULL DEFAULT 0.00,
    total_out DECIMAL(12,2) NOT NULL DEFAULT 0.00,
    net_amount DECIMAL(12,2) NOT NULL DEFAULT 0.00,
    closed_by INT NULL,
    status VARCHAR(20) NOT NULL DEFAULT 'closed',
    note VARCHAR(255) DEFAULT '',
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS notifications (
    id INT AUTO_INCREMENT PRIMARY KEY,
    user_id INT NULL,
    title VARCHAR(150) NOT NULL,
    message TEXT NOT NULL,
    link VARCHAR(255) DEFAULT '',
    is_read TINYINT(1) NOT NULL DEFAULT 0,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS audit_log (
    id INT AUTO_INCREMENT PRIMARY KEY,
    user_id INT NULL,
    action VARCHAR(80) NOT NULL,
    entity_type VARCHAR(50) DEFAULT '',
    entity_id INT NULL,
    details TEXT,
    ip_address VARCHAR(50) DEFAULT '',
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS settings (
    `key` VARCHAR(100) PRIMARY KEY,
    `value` TEXT,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS monthly_charges (
    id INT AUTO_INCREMENT PRIMARY KEY,
    student_id INT NOT NULL,
    group_id INT NULL,
    charge_type VARCHAR(20) NOT NULL DEFAULT 'tuition',
    period_month VARCHAR(7) NOT NULL,
    amount DECIMAL(12,2) NOT NULL,
    created_by INT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    UNIQUE KEY uniq_charge (student_id, group_id, charge_type, period_month),
    FOREIGN KEY (student_id) REFERENCES students(id) ON DELETE CASCADE,
    FOREIGN KEY (group_id) REFERENCES study_groups(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS installments (
    id INT AUTO_INCREMENT PRIMARY KEY,
    student_id INT NOT NULL,
    title VARCHAR(150) NOT NULL,
    due_date DATE NOT NULL,
    amount DECIMAL(12,2) NOT NULL,
    paid_amount DECIMAL(12,2) NOT NULL DEFAULT 0.00,
    status VARCHAR(20) NOT NULL DEFAULT 'pending',
    note VARCHAR(255) DEFAULT '',
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (student_id) REFERENCES students(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS tasks (
    id INT AUTO_INCREMENT PRIMARY KEY,
    title VARCHAR(200) NOT NULL,
    due_date DATE NOT NULL,
    due_time VARCHAR(10) DEFAULT '',
    priority VARCHAR(20) NOT NULL DEFAULT 'normal',
    status VARCHAR(20) NOT NULL DEFAULT 'pending',
    lead_id INT NULL,
    student_id INT NULL,
    assigned_to INT NULL,
    created_by INT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (lead_id) REFERENCES leads(id) ON DELETE SET NULL,
    FOREIGN KEY (student_id) REFERENCES students(id) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS ledger_entries (
    id INT AUTO_INCREMENT PRIMARY KEY,
    student_id INT NOT NULL,
    entry_date DATE NOT NULL,
    kind VARCHAR(20) NOT NULL,
    amount DECIMAL(12,2) NOT NULL,
    group_id INT NULL,
    ref_table VARCHAR(30) NULL,
    ref_id INT NULL,
    note VARCHAR(255) DEFAULT '',
    created_by INT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    KEY idx_ledger_student (student_id, entry_date),
    KEY idx_ledger_ref (ref_table, ref_id),
    FOREIGN KEY (student_id) REFERENCES students(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS enrollment_events (
    id INT AUTO_INCREMENT PRIMARY KEY,
    enrollment_id INT NOT NULL,
    student_id INT NOT NULL,
    group_id INT NOT NULL,
    event VARCHAR(20) NOT NULL,
    event_date DATE NOT NULL,
    old_value VARCHAR(100) DEFAULT '',
    new_value VARCHAR(100) DEFAULT '',
    note VARCHAR(255) DEFAULT '',
    created_by INT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    KEY idx_enr_events (enrollment_id, event_date),
    FOREIGN KEY (enrollment_id) REFERENCES enrollments(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS salary_adjustments (
    id INT AUTO_INCREMENT PRIMARY KEY,
    teacher_id INT NOT NULL,
    period_month VARCHAR(7) NOT NULL,
    kind VARCHAR(20) NOT NULL,
    amount DECIMAL(12,2) NOT NULL,
    reason VARCHAR(255) DEFAULT '',
    created_by INT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    KEY idx_sal_adj (teacher_id, period_month),
    FOREIGN KEY (teacher_id) REFERENCES teachers(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS salary_closings (
    id INT AUTO_INCREMENT PRIMARY KEY,
    teacher_id INT NOT NULL,
    period_month VARCHAR(7) NOT NULL,
    total DECIMAL(12,2) NOT NULL,
    details TEXT,
    closed_by INT NULL,
    closed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    UNIQUE KEY uniq_salary_close (teacher_id, period_month),
    FOREIGN KEY (teacher_id) REFERENCES teachers(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
CREATE TABLE IF NOT EXISTS parent_links (
    id INT AUTO_INCREMENT PRIMARY KEY,
    student_id INT NOT NULL,
    chat_id VARCHAR(40) NOT NULL,
    tg_name VARCHAR(150) NULL,
    is_active TINYINT NOT NULL DEFAULT 1,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    UNIQUE KEY uniq_parent_link (student_id, chat_id),
    INDEX idx_parent_chat (chat_id),
    FOREIGN KEY (student_id) REFERENCES students(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS parent_link_codes (
    code VARCHAR(40) PRIMARY KEY,
    student_id INT NOT NULL,
    created_by INT NULL,
    expires_at DATETIME NOT NULL,
    used_at DATETIME NULL,
    used_chat_id VARCHAR(40) NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (student_id) REFERENCES students(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS parent_messages (
    id INT AUTO_INCREMENT PRIMARY KEY,
    student_id INT NULL,
    chat_id VARCHAR(40) NOT NULL,
    kind VARCHAR(30) NOT NULL,
    dedupe_key VARCHAR(120) NOT NULL,
    text TEXT NOT NULL,
    not_before DATETIME NOT NULL,
    status VARCHAR(20) NOT NULL DEFAULT 'pending',
    attempts INT NOT NULL DEFAULT 0,
    error VARCHAR(255) NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    sent_at DATETIME NULL,
    UNIQUE KEY uniq_parent_msg (dedupe_key, chat_id),
    INDEX idx_parent_msg_status (status, not_before)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
CREATE TABLE IF NOT EXISTS debt_actions (
    id INT AUTO_INCREMENT PRIMARY KEY,
    student_id INT NOT NULL,
    result VARCHAR(30) NOT NULL,
    note VARCHAR(500) DEFAULT '',
    promise_date DATE NULL,
    promise_amount DECIMAL(12,2) NULL,
    next_contact DATE NULL,
    debt_at_time DECIMAL(12,2) NULL,
    created_by INT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    INDEX idx_debt_actions_student (student_id, id),
    FOREIGN KEY (student_id) REFERENCES students(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
CREATE TABLE IF NOT EXISTS month_closings (
    id INT AUTO_INCREMENT PRIMARY KEY,
    period_month VARCHAR(7) NOT NULL,
    snapshot TEXT,
    closed_by INT NULL,
    closed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    UNIQUE KEY uniq_month_close (period_month)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
CREATE TABLE IF NOT EXISTS product_requests (
    id INT AUTO_INCREMENT PRIMARY KEY,
    full_name VARCHAR(150) NOT NULL,
    center_name VARCHAR(200) NOT NULL,
    phone VARCHAR(50) NOT NULL,
    city VARCHAR(100) DEFAULT '',
    students VARCHAR(30) DEFAULT '',
    note VARCHAR(1000) DEFAULT '',
    status VARCHAR(20) NOT NULL DEFAULT 'yangi',
    ip_address VARCHAR(60) DEFAULT '',
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
"""


SQLITE_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS branches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    address TEXT DEFAULT '',
    phone TEXT DEFAULT '',
    is_active INTEGER NOT NULL DEFAULT 1,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS rooms (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    branch_id INTEGER NULL,
    name TEXT NOT NULL,
    capacity INTEGER NOT NULL DEFAULT 16,
    is_active INTEGER NOT NULL DEFAULT 1,
    FOREIGN KEY (branch_id) REFERENCES branches(id) ON DELETE SET NULL
);
CREATE TABLE IF NOT EXISTS teachers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    full_name TEXT NOT NULL,
    phone TEXT DEFAULT '',
    specialty TEXT DEFAULT '',
    bio TEXT DEFAULT '',
    salary_percent REAL NOT NULL DEFAULT 40.0,
    hourly_rate REAL NOT NULL DEFAULT 0.0,
    is_active INTEGER NOT NULL DEFAULT 1,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    full_name TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'receptionist',
    phone TEXT DEFAULT '',
    branch_id INTEGER NULL,
    teacher_id INTEGER NULL,
    is_active INTEGER NOT NULL DEFAULT 1,
    failed_attempts INTEGER NOT NULL DEFAULT 0,
    locked_until TEXT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (branch_id) REFERENCES branches(id) ON DELETE SET NULL,
    FOREIGN KEY (teacher_id) REFERENCES teachers(id) ON DELETE SET NULL
);
CREATE TABLE IF NOT EXISTS courses (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    code TEXT DEFAULT '',
    duration_months INTEGER NOT NULL DEFAULT 6,
    monthly_fee REAL NOT NULL DEFAULT 0.0,
    description TEXT DEFAULT '',
    is_active INTEGER NOT NULL DEFAULT 1,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS study_groups (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    course_id INTEGER NOT NULL,
    teacher_id INTEGER NULL,
    branch_id INTEGER NULL,
    room_id INTEGER NULL,
    schedule_days TEXT DEFAULT 'Du-Chor-Ju',
    schedule_time TEXT DEFAULT '14:00 - 16:00',
    start_date TEXT NULL,
    end_date TEXT NULL,
    max_students INTEGER NOT NULL DEFAULT 16,
    status TEXT NOT NULL DEFAULT 'active',
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (course_id) REFERENCES courses(id) ON DELETE CASCADE,
    FOREIGN KEY (teacher_id) REFERENCES teachers(id) ON DELETE SET NULL,
    FOREIGN KEY (branch_id) REFERENCES branches(id) ON DELETE SET NULL,
    FOREIGN KEY (room_id) REFERENCES rooms(id) ON DELETE SET NULL
);
CREATE TABLE IF NOT EXISTS students (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    full_name TEXT NOT NULL,
    phone TEXT NOT NULL,
    parent_name TEXT DEFAULT '',
    parent_phone TEXT DEFAULT '',
    birth_date TEXT NULL,
    address TEXT DEFAULT '',
    branch_id INTEGER NULL,
    balance REAL NOT NULL DEFAULT 0.0,
    meal_fee REAL NOT NULL DEFAULT 0.0,
    transport_fee REAL NOT NULL DEFAULT 0.0,
    family_discount_pct REAL NOT NULL DEFAULT 0.0,
    notes TEXT DEFAULT '',
    status TEXT NOT NULL DEFAULT 'active',
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (branch_id) REFERENCES branches(id) ON DELETE SET NULL
);
CREATE TABLE IF NOT EXISTS enrollments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    student_id INTEGER NOT NULL,
    group_id INTEGER NOT NULL,
    enrolled_at TEXT NOT NULL,
    monthly_fee REAL NOT NULL DEFAULT 0.0,
    discount_percent REAL NOT NULL DEFAULT 0.0,
    status TEXT NOT NULL DEFAULT 'active',
    note TEXT DEFAULT '',
    UNIQUE (student_id, group_id),
    FOREIGN KEY (student_id) REFERENCES students(id) ON DELETE CASCADE,
    FOREIGN KEY (group_id) REFERENCES study_groups(id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS attendance (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    student_id INTEGER NOT NULL,
    group_id INTEGER NOT NULL,
    lesson_date TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'keldi',
    note TEXT DEFAULT '',
    marked_by INTEGER NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (student_id, group_id, lesson_date),
    FOREIGN KEY (student_id) REFERENCES students(id) ON DELETE CASCADE,
    FOREIGN KEY (group_id) REFERENCES study_groups(id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS grades (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    student_id INTEGER NOT NULL,
    group_id INTEGER NOT NULL,
    grade_type TEXT NOT NULL DEFAULT 'nazorat',
    title TEXT NOT NULL,
    score REAL NOT NULL DEFAULT 0.0,
    max_score REAL NOT NULL DEFAULT 100.0,
    grade_date TEXT NOT NULL,
    comment TEXT DEFAULT '',
    graded_by INTEGER NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (student_id) REFERENCES students(id) ON DELETE CASCADE,
    FOREIGN KEY (group_id) REFERENCES study_groups(id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS payments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    student_id INTEGER NOT NULL,
    group_id INTEGER NULL,
    amount REAL NOT NULL,
    method TEXT NOT NULL DEFAULT 'naqd',
    payment_date TEXT NOT NULL,
    receipt_no TEXT DEFAULT '',
    note TEXT DEFAULT '',
    is_refund INTEGER NOT NULL DEFAULT 0,
    created_by INTEGER NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (student_id) REFERENCES students(id) ON DELETE CASCADE,
    FOREIGN KEY (group_id) REFERENCES study_groups(id) ON DELETE SET NULL
);
CREATE TABLE IF NOT EXISTS expenses (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    branch_id INTEGER NULL,
    category TEXT NOT NULL DEFAULT 'boshqa',
    amount REAL NOT NULL,
    expense_date TEXT NOT NULL,
    description TEXT DEFAULT '',
    created_by INTEGER NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (branch_id) REFERENCES branches(id) ON DELETE SET NULL
);
CREATE TABLE IF NOT EXISTS teacher_payouts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    teacher_id INTEGER NOT NULL,
    amount REAL NOT NULL,
    payout_date TEXT NOT NULL,
    period_month TEXT DEFAULT '',
    note TEXT DEFAULT '',
    created_by INTEGER NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (teacher_id) REFERENCES teachers(id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS schedule (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    group_id INTEGER NOT NULL,
    day_of_week INTEGER NOT NULL,
    start_time TEXT NOT NULL,
    end_time TEXT NOT NULL,
    room_id INTEGER NULL,
    FOREIGN KEY (group_id) REFERENCES study_groups(id) ON DELETE CASCADE,
    FOREIGN KEY (room_id) REFERENCES rooms(id) ON DELETE SET NULL
);
CREATE TABLE IF NOT EXISTS leads (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    full_name TEXT NOT NULL,
    phone TEXT NOT NULL,
    course_id INTEGER NULL,
    branch_id INTEGER NULL,
    source TEXT NOT NULL DEFAULT 'sayt',
    status TEXT NOT NULL DEFAULT 'yangi',
    note TEXT DEFAULT '',
    ai_score INTEGER NULL,
    assigned_to INTEGER NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (course_id) REFERENCES courses(id) ON DELETE SET NULL,
    FOREIGN KEY (branch_id) REFERENCES branches(id) ON DELETE SET NULL
);
CREATE TABLE IF NOT EXISTS cash_closings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    closing_date TEXT NOT NULL,
    branch_id INTEGER NULL,
    total_in REAL NOT NULL DEFAULT 0.0,
    total_out REAL NOT NULL DEFAULT 0.0,
    net_amount REAL NOT NULL DEFAULT 0.0,
    closed_by INTEGER NULL,
    status TEXT NOT NULL DEFAULT 'closed',
    note TEXT DEFAULT '',
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS notifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NULL,
    title TEXT NOT NULL,
    message TEXT NOT NULL,
    link TEXT DEFAULT '',
    is_read INTEGER NOT NULL DEFAULT 0,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NULL,
    action TEXT NOT NULL,
    entity_type TEXT DEFAULT '',
    entity_id INTEGER NULL,
    details TEXT DEFAULT '',
    ip_address TEXT DEFAULT '',
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS settings (
    `key` TEXT PRIMARY KEY,
    `value` TEXT,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS monthly_charges (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    student_id INTEGER NOT NULL,
    group_id INTEGER NULL,
    charge_type TEXT NOT NULL DEFAULT 'tuition',
    period_month TEXT NOT NULL,
    amount REAL NOT NULL,
    created_by INTEGER NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (student_id, group_id, charge_type, period_month),
    FOREIGN KEY (student_id) REFERENCES students(id) ON DELETE CASCADE,
    FOREIGN KEY (group_id) REFERENCES study_groups(id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS installments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    student_id INTEGER NOT NULL,
    title TEXT NOT NULL,
    due_date TEXT NOT NULL,
    amount REAL NOT NULL,
    paid_amount REAL NOT NULL DEFAULT 0.0,
    status TEXT NOT NULL DEFAULT 'pending',
    note TEXT DEFAULT '',
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (student_id) REFERENCES students(id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    due_date TEXT NOT NULL,
    due_time TEXT DEFAULT '',
    priority TEXT NOT NULL DEFAULT 'normal',
    status TEXT NOT NULL DEFAULT 'pending',
    lead_id INTEGER NULL,
    student_id INTEGER NULL,
    assigned_to INTEGER NULL,
    created_by INTEGER NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (lead_id) REFERENCES leads(id) ON DELETE SET NULL,
    FOREIGN KEY (student_id) REFERENCES students(id) ON DELETE SET NULL
);
CREATE TABLE IF NOT EXISTS ledger_entries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    student_id INTEGER NOT NULL,
    entry_date TEXT NOT NULL,
    kind TEXT NOT NULL,
    amount REAL NOT NULL,
    group_id INTEGER NULL,
    ref_table TEXT NULL,
    ref_id INTEGER NULL,
    note TEXT DEFAULT '',
    created_by INTEGER NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (student_id) REFERENCES students(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_ledger_student ON ledger_entries (student_id, entry_date);
CREATE INDEX IF NOT EXISTS idx_ledger_ref ON ledger_entries (ref_table, ref_id);
CREATE TABLE IF NOT EXISTS enrollment_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    enrollment_id INTEGER NOT NULL,
    student_id INTEGER NOT NULL,
    group_id INTEGER NOT NULL,
    event TEXT NOT NULL,
    event_date TEXT NOT NULL,
    old_value TEXT DEFAULT '',
    new_value TEXT DEFAULT '',
    note TEXT DEFAULT '',
    created_by INTEGER NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (enrollment_id) REFERENCES enrollments(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_enr_events ON enrollment_events (enrollment_id, event_date);
CREATE TABLE IF NOT EXISTS salary_adjustments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    teacher_id INTEGER NOT NULL,
    period_month TEXT NOT NULL,
    kind TEXT NOT NULL,
    amount REAL NOT NULL,
    reason TEXT DEFAULT '',
    created_by INTEGER NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (teacher_id) REFERENCES teachers(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_sal_adj ON salary_adjustments (teacher_id, period_month);
CREATE TABLE IF NOT EXISTS salary_closings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    teacher_id INTEGER NOT NULL,
    period_month TEXT NOT NULL,
    total REAL NOT NULL,
    details TEXT,
    closed_by INTEGER NULL,
    closed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (teacher_id, period_month),
    FOREIGN KEY (teacher_id) REFERENCES teachers(id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS parent_links (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    student_id INTEGER NOT NULL,
    chat_id TEXT NOT NULL,
    tg_name TEXT NULL,
    is_active INTEGER NOT NULL DEFAULT 1,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (student_id, chat_id),
    FOREIGN KEY (student_id) REFERENCES students(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_parent_chat ON parent_links (chat_id);
CREATE TABLE IF NOT EXISTS parent_link_codes (
    code TEXT PRIMARY KEY,
    student_id INTEGER NOT NULL,
    created_by INTEGER NULL,
    expires_at TEXT NOT NULL,
    used_at TEXT NULL,
    used_chat_id TEXT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (student_id) REFERENCES students(id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS parent_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    student_id INTEGER NULL,
    chat_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    dedupe_key TEXT NOT NULL,
    text TEXT NOT NULL,
    not_before TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 0,
    error TEXT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    sent_at TEXT NULL,
    UNIQUE (dedupe_key, chat_id)
);
CREATE INDEX IF NOT EXISTS idx_parent_msg_status ON parent_messages (status, not_before);
CREATE TABLE IF NOT EXISTS debt_actions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    student_id INTEGER NOT NULL,
    result TEXT NOT NULL,
    note TEXT DEFAULT '',
    promise_date TEXT NULL,
    promise_amount REAL NULL,
    next_contact TEXT NULL,
    debt_at_time REAL NULL,
    created_by INTEGER NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (student_id) REFERENCES students(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_debt_actions_student ON debt_actions (student_id, id);
CREATE TABLE IF NOT EXISTS month_closings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    period_month TEXT NOT NULL UNIQUE,
    snapshot TEXT,
    closed_by INTEGER NULL,
    closed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS product_requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    full_name TEXT NOT NULL,
    center_name TEXT NOT NULL,
    phone TEXT NOT NULL,
    city TEXT DEFAULT '',
    students TEXT DEFAULT '',
    note TEXT DEFAULT '',
    status TEXT NOT NULL DEFAULT 'yangi',
    ip_address TEXT DEFAULT '',
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
"""


def _column_exists(table, column):
    if is_sqlite():
        rows = query(f"PRAGMA table_info({table})")
        return any(r["name"] == column for r in rows)
    row = query(
        "SELECT COUNT(*) AS c FROM information_schema.COLUMNS "
        "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s AND COLUMN_NAME = %s",
        (table, column),
        one=True,
    )
    return bool(row and row["c"])


def _index_exists(table, index):
    if is_sqlite():
        rows = query(f"PRAGMA index_list({table})")
        return any(r["name"] == index for r in rows)
    row = query(
        "SELECT COUNT(*) AS c FROM information_schema.STATISTICS "
        "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s AND INDEX_NAME = %s",
        (table, index),
        one=True,
    )
    return bool(row and row["c"])


def migrate_schema():
    """Safely add new columns to existing tables without dropping data."""
    if not is_sqlite():
        alters = [
            ("students", "meal_fee", "ALTER TABLE students ADD COLUMN meal_fee DECIMAL(12,2) NOT NULL DEFAULT 0.00 AFTER balance"),
            ("students", "transport_fee", "ALTER TABLE students ADD COLUMN transport_fee DECIMAL(12,2) NOT NULL DEFAULT 0.00 AFTER meal_fee"),
            ("students", "family_discount_pct", "ALTER TABLE students ADD COLUMN family_discount_pct DECIMAL(5,2) NOT NULL DEFAULT 0.00 AFTER transport_fee"),
            ("monthly_charges", "charge_type", "ALTER TABLE monthly_charges ADD COLUMN charge_type VARCHAR(20) NOT NULL DEFAULT 'tuition' AFTER group_id"),
            ("teachers", "hourly_rate", "ALTER TABLE teachers ADD COLUMN hourly_rate DECIMAL(12,2) NOT NULL DEFAULT 0.00 AFTER salary_percent"),
        ]
        for tbl, col, sql in alters:
            if not _column_exists(tbl, col):
                execute(sql)
        # Allow NULL group_id in monthly_charges for meal/transport
        try:
            execute("ALTER TABLE monthly_charges MODIFY COLUMN group_id INT NULL")
        except Exception:
            pass

    # Ikkala baza (MySQL va SQLite) uchun umumiy migratsiyalar
    if not _column_exists("users", "must_change_password"):
        execute("ALTER TABLE users ADD COLUMN must_change_password INTEGER NOT NULL DEFAULT 0")
    if not _column_exists("payments", "refund_of"):
        execute("ALTER TABLE payments ADD COLUMN refund_of INTEGER NULL")
        _backfill_refund_links()
    # Qisman qaytarish: bitta to'lov bir necha marta (jami to'lovdan oshmagan holda) qaytarilishi mumkin.
    # Eski noyob indeks o'rniga oddiy indeks; jami summa tranzaksiya ichida tekshiriladi.
    if _index_exists("payments", "uniq_refund_of"):
        execute("DROP INDEX uniq_refund_of" + ("" if is_sqlite() else " ON payments"))
    if not _index_exists("payments", "idx_refund_of"):
        execute("CREATE INDEX idx_refund_of ON payments (refund_of)")

    # Maosh formulasi sozlamalari va to'lov turi (maosh / avans)
    for tbl, col, ddl in (
        ("teachers", "salary_base", "VARCHAR(10) NOT NULL DEFAULT 'accrued'"),
        ("teachers", "per_student_rate", "DECIMAL(12,2) NOT NULL DEFAULT 0"),
        ("teachers", "fixed_salary", "DECIMAL(12,2) NOT NULL DEFAULT 0"),
        ("teachers", "kpi_bonus", "INTEGER NOT NULL DEFAULT 1"),
        ("teacher_payouts", "kind", "VARCHAR(10) NOT NULL DEFAULT 'salary'"),
        ("teacher_payouts", "method", "VARCHAR(20) NOT NULL DEFAULT 'naqd'"),
    ):
        if not _column_exists(tbl, col):
            execute(f"ALTER TABLE {tbl} ADD COLUMN {col} {ddl}")

    # Guruhdan chiqqan sana: oylik shu kungacha hisoblanadi
    if not _column_exists("enrollments", "left_at"):
        execute("ALTER TABLE enrollments ADD COLUMN left_at DATE NULL")

    # To'lov formasining bir martalik kaliti: ikki marta bosish ikkita to'lov yozmaydi
    if not _column_exists("payments", "client_token"):
        execute("ALTER TABLE payments ADD COLUMN client_token VARCHAR(40) NULL")
    if not _index_exists("payments", "uniq_payment_token"):
        execute("CREATE UNIQUE INDEX uniq_payment_token ON payments (client_token)")

    # Kassa: sanalgan naqd, farq va bir kunda bir filial uchun bitta yopish
    for col, ddl in (
        ("branch_key", "INTEGER NOT NULL DEFAULT 0"),
        ("expected_cash", "DECIMAL(12,2) NOT NULL DEFAULT 0"),
        ("counted_cash", "DECIMAL(12,2) NULL"),
        ("difference", "DECIMAL(12,2) NOT NULL DEFAULT 0"),
        ("non_cash_in", "DECIMAL(12,2) NOT NULL DEFAULT 0"),
    ):
        if not _column_exists("cash_closings", col):
            execute(f"ALTER TABLE cash_closings ADD COLUMN {col} {ddl}")
    if not _index_exists("cash_closings", "uniq_closing_day"):
        execute("UPDATE cash_closings SET branch_key = COALESCE(branch_id, 0)")
        # Eski takroriy yopishlardan faqat oxirgisi qoladi: noyob kalit qo'yish uchun
        dups = query(
            "SELECT closing_date, branch_key, MAX(id) AS keep_id FROM cash_closings "
            "GROUP BY closing_date, branch_key HAVING COUNT(*) > 1"
        )
        for d in dups:
            execute(
                "UPDATE cash_closings SET branch_key = -id WHERE closing_date = %s AND branch_key = %s AND id != %s",
                (d["closing_date"], d["branch_key"], d["keep_id"]),
            )
        execute("CREATE UNIQUE INDEX uniq_closing_day ON cash_closings (closing_date, branch_key)")

    _flag_default_passwords()
    _rename_old_brand()


def _backfill_refund_links():
    """Eski qaytarishlarni (izohdagi chek raqami orqali) asl to'lovga bog'laydi."""
    refunds = query("SELECT id, note FROM payments WHERE is_refund = 1 AND refund_of IS NULL ORDER BY id")
    linked = set()
    for r in refunds:
        note = r.get("note") or ""
        if "(#" not in note:
            continue
        receipt_no = note.split("(#", 1)[1].rstrip(")")
        orig = query(
            "SELECT id FROM payments WHERE receipt_no = %s AND is_refund = 0 ORDER BY id LIMIT 1",
            (receipt_no,),
            one=True,
        )
        if orig and orig["id"] not in linked:
            execute("UPDATE payments SET refund_of = %s WHERE id = %s", (orig["id"], r["id"]))
            linked.add(orig["id"])


def _rename_old_brand():
    """Eski "Algoritm" nomi qolgan bo'lsa (namoyish ma'lumotlari), bir marta yangi nomga almashtiriladi."""
    if query("SELECT `value` FROM settings WHERE `key` = 'brand_renamed'", one=True):
        return
    for key, old, new in (("school_name", "Algoritm", config.SCHOOL_NAME),
                          ("school_subtitle", "Zamonaviy Ta'lim Markazi", config.SCHOOL_SUBTITLE),
                          ("footer_text", "Algoritm%", f"{config.SCHOOL_NAME} CRM")):
        execute("UPDATE settings SET `value` = %s WHERE `key` = %s AND `value` LIKE %s", (new, key, old))
    execute("INSERT INTO settings (`key`, `value`) VALUES ('brand_renamed', '1')")


def _flag_default_passwords():
    """Standart demo parollari bilan qolgan hisoblarni parolni almashtirishga majburlaydi."""
    if config.SEED_DEMO_PASSWORDS or not config.FORCE_PASSWORD_CHANGE:
        return
    done = query("SELECT `value` FROM settings WHERE `key` = 'default_pw_checked'", one=True)
    if done:
        return
    for uname, pwd in DEMO_PASSWORDS.items():
        u = query("SELECT id, password_hash FROM users WHERE username = %s", (uname,), one=True)
        if u and check_password_hash(u["password_hash"], pwd):
            execute("UPDATE users SET must_change_password = 1 WHERE id = %s", (u["id"],))
    execute("INSERT INTO settings (`key`, `value`) VALUES ('default_pw_checked', '1')")


def seed_initial_data():
    """Seed demo data if database is empty."""
    existing = query("SELECT COUNT(*) AS c FROM users", one=True)
    if existing and existing["c"] > 0:
        return

    # 1. Branches
    b1 = execute(
        "INSERT INTO branches (name, address, phone) VALUES (%s, %s, %s)",
        ("Yunusobod filiali (Bosh ofis)", "Toshkent sh., Yunusobod tumani, Amir Temur 108", "+998 71 200 10 10")
    )
    b2 = execute(
        "INSERT INTO branches (name, address, phone) VALUES (%s, %s, %s)",
        ("Chilonzor filiali", "Toshkent sh., Chilonzor tumani, Bunyodkor 15", "+998 71 200 20 20")
    )

    # 2. Rooms
    r1 = execute("INSERT INTO rooms (branch_id, name, capacity) VALUES (%s, %s, %s)", (b1, "101-xona (Python Lab)", 16))
    r2 = execute("INSERT INTO rooms (branch_id, name, capacity) VALUES (%s, %s, %s)", (b1, "102-xona (Frontend)", 16))
    r3 = execute("INSERT INTO rooms (branch_id, name, capacity) VALUES (%s, %s, %s)", (b1, "201-xona (Matematika)", 20))
    r4 = execute("INSERT INTO rooms (branch_id, name, capacity) VALUES (%s, %s, %s)", (b2, "A-1 xona (IT)", 14))

    # 3. Teachers
    t1 = execute(
        "INSERT INTO teachers (full_name, phone, specialty, bio, salary_percent) VALUES (%s, %s, %s, %s, %s)",
        ("Azizbek Karimov", "+998 90 111 22 33", "Python & Backend", "5 yillik tajribaga ega Senior Python dasturchi", 45.00)
    )
    t2 = execute(
        "INSERT INTO teachers (full_name, phone, specialty, bio, salary_percent) VALUES (%s, %s, %s, %s, %s)",
        ("Madina Rustamova", "+998 90 222 33 44", "Frontend (React / JS)", "Zamonaviy web interfeyslar mutaxassisi", 40.00)
    )
    t3 = execute(
        "INSERT INTO teachers (full_name, phone, specialty, bio, salary_percent) VALUES (%s, %s, %s, %s, %s)",
        ("Sardorbek Alimov", "+998 90 333 44 55", "Algoritmlar va Matematika", "Olimpiada g'oliblari ustozi", 45.00)
    )
    t4 = execute(
        "INSERT INTO teachers (full_name, phone, specialty, bio, salary_percent) VALUES (%s, %s, %s, %s, %s)",
        ("Dilnoza Tursunova", "+998 90 444 55 66", "IT English & IELTS", "IELTS 8.0 sertifikat sohibasi", 40.00)
    )

    # 4. Users
    demo_users = [
        ("admin", "Alisher Navoiy (Direktor)", "admin", "+998 90 100 00 01", None, None),
        ("manager", "Jasur Rahimov", "manager", "+998 90 100 00 02", b1, None),
        ("teacher", "Azizbek Karimov", "teacher", "+998 90 111 22 33", b1, t1),
        ("buxgalter", "Nilufar Saidova", "accountant", "+998 90 100 00 03", None, None),
        ("qabul", "Zarina Umarova", "receptionist", "+998 90 100 00 04", b1, None),
    ]
    demo_mode = config.SEED_DEMO_PASSWORDS
    created = []
    for uname, fname, role, phone, br, tid in demo_users:
        if demo_mode:
            pwd = DEMO_PASSWORDS[uname]
        elif uname == "admin" and config.ADMIN_PASSWORD:
            pwd = config.ADMIN_PASSWORD
        else:
            pwd = secrets.token_urlsafe(9)
        execute(
            "INSERT INTO users (username, password_hash, full_name, role, phone, branch_id, teacher_id, must_change_password) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
            (uname, generate_password_hash(pwd), fname, role, phone, br, tid,
             0 if (demo_mode or not config.FORCE_PASSWORD_CHANGE) else 1)
        )
        created.append((uname, pwd))
    if not demo_mode:
        print("=" * 60)
        print("BOSHLANG'ICH LOGIN/PAROLLAR (birinchi kirishda almashtiriladi):")
        for uname, pwd in created:
            shown = "(ADMIN_PASSWORD dan)" if uname == "admin" and config.ADMIN_PASSWORD else pwd
            print(f"  {uname:<10} {shown}")
        print("=" * 60, flush=True)

    # 5. Courses
    c1 = execute(
        "INSERT INTO courses (name, code, duration_months, monthly_fee, description) VALUES (%s, %s, %s, %s, %s)",
        ("Python Backend Pro", "PY-PRO", 6, 950000, "Python, Django/Flask, PostgreSQL, REST API va Telegram botlar")
    )
    c2 = execute(
        "INSERT INTO courses (name, code, duration_months, monthly_fee, description) VALUES (%s, %s, %s, %s, %s)",
        ("Frontend Web Dasturlash", "FE-WEB", 6, 900000, "HTML5, CSS3, JavaScript, TypeScript va React")
    )
    c3 = execute(
        "INSERT INTO courses (name, code, duration_months, monthly_fee, description) VALUES (%s, %s, %s, %s, %s)",
        ("Algoritmlar va Sport Dasturlash", "ALG-101", 4, 800000, "C++, ma'lumotlar tuzilmasi, dinamik dasturlash va olimpiada")
    )
    c4 = execute(
        "INSERT INTO courses (name, code, duration_months, monthly_fee, description) VALUES (%s, %s, %s, %s, %s)",
        ("IT uchun Ingliz tili", "IT-ENG", 4, 650000, "Texnik ingliz tili, suhbat va hujjatlar bilan ishlash")
    )

    # 6. Study Groups
    g1 = execute(
        "INSERT INTO study_groups (name, course_id, teacher_id, branch_id, room_id, schedule_days, schedule_time, start_date, max_students, status) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, CURDATE(), %s, 'active')",
        ("PY-24 (Kunduzgi)", c1, t1, b1, r1, "Du-Chor-Ju", "14:00 - 16:00", 16)
    )
    g2 = execute(
        "INSERT INTO study_groups (name, course_id, teacher_id, branch_id, room_id, schedule_days, schedule_time, start_date, max_students, status) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, CURDATE(), %s, 'active')",
        ("FE-18 (Kechki)", c2, t2, b1, r2, "Se-Pay-Shan", "18:30 - 20:30", 16)
    )
    g3 = execute(
        "INSERT INTO study_groups (name, course_id, teacher_id, branch_id, room_id, schedule_days, schedule_time, start_date, max_students, status) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, CURDATE(), %s, 'active')",
        ("OLY-09 (Olimpiada)", c3, t3, b1, r3, "Du-Chor-Ju", "16:00 - 18:00", 18)
    )
    g4 = execute(
        "INSERT INTO study_groups (name, course_id, teacher_id, branch_id, room_id, schedule_days, schedule_time, start_date, max_students, status) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, CURDATE(), %s, 'active')",
        ("CH-PY-05", c1, t1, b2, r4, "Se-Pay-Shan", "15:00 - 17:00", 14)
    )

    # 7. Schedule entries
    for day in (1, 3, 5):
        execute("INSERT INTO schedule (group_id, day_of_week, start_time, end_time, room_id) VALUES (%s, %s, %s, %s, %s)", (g1, day, "14:00", "16:00", r1))
        execute("INSERT INTO schedule (group_id, day_of_week, start_time, end_time, room_id) VALUES (%s, %s, %s, %s, %s)", (g3, day, "16:00", "18:00", r3))
    for day in (2, 4, 6):
        execute("INSERT INTO schedule (group_id, day_of_week, start_time, end_time, room_id) VALUES (%s, %s, %s, %s, %s)", (g2, day, "18:30", "20:30", r2))
        execute("INSERT INTO schedule (group_id, day_of_week, start_time, end_time, room_id) VALUES (%s, %s, %s, %s, %s)", (g4, day, "15:00", "17:00", r4))

    # 8. Students
    sample_students = [
        ("Abdulloh Olimov", "+998 90 501 11 01", "Olim aka", "+998 90 501 00 01", b1, 950000, g1, 950000),
        ("Mohira Qodirova", "+998 90 502 22 02", "Kamola opa", "+998 90 502 00 02", b1, 0, g1, 950000),
        ("Behruz Toshmatov", "+998 91 503 33 03", "Sherzod aka", "+998 91 503 00 03", b1, -450000, g1, 950000),
        ("Sevinch Ergasheva", "+998 93 504 44 04", "Gulnora opa", "+998 93 504 00 04", b1, 900000, g2, 900000),
        ("Diyorbek Xolmatov", "+998 94 505 55 05", "Bahrom aka", "+998 94 505 00 05", b1, -900000, g2, 900000),
        ("Javohir Mirzayev", "+998 95 506 66 06", "Sanjar aka", "+998 95 506 00 06", b1, 800000, g3, 800000),
        ("Asalxon Sobirova", "+998 97 507 77 07", "Dilfuza opa", "+998 97 507 00 07", b1, 0, g3, 800000),
        ("Shohrux Nazarov", "+998 99 508 88 08", "Rustam aka", "+998 99 508 00 08", b2, 950000, g4, 950000),
        ("Muslima Hamidova", "+998 90 509 99 09", "Farhod aka", "+998 90 509 00 09", b2, -300000, g4, 950000),
    ]
    for name, phone, pname, pphone, br, bal, gid, fee in sample_students:
        sid = execute(
            "INSERT INTO students (full_name, phone, parent_name, parent_phone, branch_id, balance) "
            "VALUES (%s, %s, %s, %s, %s, %s)",
            (name, phone, pname, pphone, br, bal)
        )
        execute(
            "INSERT INTO enrollments (student_id, group_id, enrolled_at, monthly_fee) VALUES (%s, %s, CURDATE(), %s)",
            (sid, gid, fee)
        )
        if bal > 0:
            execute(
                "INSERT INTO payments (student_id, group_id, amount, method, payment_date, receipt_no, note) "
                "VALUES (%s, %s, %s, 'click', CURDATE(), %s, %s)",
                (sid, gid, bal, f"{config.RECEIPT_PREFIX}-{sid:04d}", "Oylik kurs to'lovi")
            )

    # 9. Leads
    sample_leads = [
        ("Temurmalik Jo'rayev", "+998 90 777 11 22", c1, b1, "instagram", "yangi", "Python kursiga qiziqmoqda, kechki guruh so'radi"),
        ("Malika Yusupova", "+998 93 888 22 33", c2, b1, "telegram", "sinov_darsi", "Ertaga sinov darsiga keladi"),
        ("Suhrob Eshmatov", "+998 94 999 33 44", c3, b1, "sayt", "qabul_qilindi", "Olimpiada tayyorgarligi bo'yicha murojaat"),
        ("Nodira Karimova", "+998 99 666 44 55", c4, b2, "tanishlar", "kutilmoqda", "Chilonzor filialiga yozilmoqchi"),
    ]
    for lname, lphone, cid, br, src, st, note in sample_leads:
        execute(
            "INSERT INTO leads (full_name, phone, course_id, branch_id, source, status, note) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s)",
            (lname, lphone, cid, br, src, st, note)
        )

    # 10. Expenses
    execute(
        "INSERT INTO expenses (branch_id, category, amount, expense_date, description) VALUES (%s, 'ijara', 8500000, CURDATE(), 'Yunusobod filiali oylik ijarasi')",
        (b1,)
    )
    execute(
        "INSERT INTO expenses (branch_id, category, amount, expense_date, description) VALUES (%s, 'reklama', 1200000, CURDATE(), 'Instagram target reklama')",
        (b1,)
    )

    # 11. Settings
    default_settings = [
        ("school_name", config.SCHOOL_NAME),
        ("school_subtitle", config.SCHOOL_SUBTITLE),
        ("school_phone", "+998 71 200 00 00"),
        ("school_address", "Toshkent sh., Yunusobod tumani"),
        ("footer_text", f"{config.SCHOOL_NAME} CRM"),
    ]
    for k, v in default_settings:
        execute("INSERT IGNORE INTO settings (`key`, `value`) VALUES (%s, %s)", (k, v))

    # 12. Notification
    execute(
        "INSERT INTO notifications (user_id, title, message, link) VALUES (NULL, %s, %s, %s)",
        (f"{config.SCHOOL_NAME} tizimi ishga tushdi!", "Tizim muvaffaqiyatli sozlandi va boshlang'ich ma'lumotlar yuklandi.", "/")
    )
