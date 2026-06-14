from flask import Flask, render_template, jsonify, request, redirect
from flask_apscheduler import APScheduler
from flask_sqlalchemy import SQLAlchemy
from flask_login import LoginManager, UserMixin, login_user, logout_user, current_user, login_required
from werkzeug.security import generate_password_hash, check_password_hash
from sqlalchemy.exc import IntegrityError
from datetime import datetime
import os
import re
import logging

# logging
logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
logger = logging.getLogger('bina_sehat')

app = Flask(__name__)
app.secret_key = os.environ.get('FLASK_SECRET_KEY') or 'dev-secret-key'
if app.secret_key == 'dev-secret-key':
    logger.warning('FLASK_SECRET_KEY tidak diset. Gunakan env var untuk produksi.')
app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///bina_sehat.db'
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False

# extensions
db = SQLAlchemy(app)
login_manager = LoginManager(app)
login_manager.login_view = 'login'


@login_manager.unauthorized_handler
def handle_unauthorized():
    # Return JSON 401 for API/AJAX requests, otherwise redirect to login page
    try:
        if request.path.startswith('/api/') or request.is_json or request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return jsonify({'sukses': False, 'msg': 'Harus login admin'}), 401
    except Exception:
        pass
    return redirect('/login')

scheduler = APScheduler()
scheduler.init_app(app)

# ====================================
# KONFIGURASI POLI
# ====================================
DATA_ANTREAN = {
    'Poli Umum': {
        'kode': 'A',
        'kuota_max': 20,
        'waktu_per_pasien': 10
    },
    'Poli Anak': {
        'kode': 'B',
        'kuota_max': 20,
        'waktu_per_pasien': 12
    },
    'Poli Lansia': {
        'kode': 'C',
        'kuota_max': 20,
        'waktu_per_pasien': 15
    },
    'IGD': {
        'kode': 'IGD',
        'kuota_max': 5,
        'waktu_per_pasien': 0
    }
}

IGD_POLI_NAMES = ['IGD', 'IGD (DARURAT)', 'IGD (GEJALA BERAT)']

def normalize_poli_label(poli):
    if not poli:
        return poli
    return 'IGD' if poli.startswith('IGD') else poli

# ====================================
# KUOTA JALUR PENJAMINAN
# ====================================
# Legacy konfigurasi jalur. Pembatasan pendaftaran sekarang dihitung berdasar kuota poli,
# sehingga nilai ini tidak lagi dipakai untuk menolak pendaftaran.
KUOTA_JALUR = {
    'BPJS': 5,
    'UM': 20,
    'ASURANSI': 10
}
ALLOWED_JALUR = ['BPJS', 'UM', 'ASURANSI']
MAX_NAMA_LENGTH = 120
MAX_KELUHAN_LENGTH = 500
# Waktu cut-off pendaftaran (format HH:MM, 24-hour). Ubah di sini untuk konfigurasi global.
CUT_OFF_TIME = os.environ.get('CUT_OFF_TIME', '22:30')
ONLINE_OPEN_TIME = os.environ.get('ONLINE_OPEN_TIME', '07:00')
OFFICE_CLOSE_TIME = os.environ.get('OFFICE_CLOSE_TIME', '22:00')

# ====================================
# MODEL DATABASE
# ====================================
class QueueItem(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    nomor_antrian = db.Column(db.String(20), unique=True, nullable=False)
    nama = db.Column(db.String(120), nullable=False)
    nik = db.Column(db.String(16), nullable=True)
    umur = db.Column(db.Integer, nullable=False)
    jalur = db.Column(db.String(20), nullable=False)
    poli = db.Column(db.String(50), nullable=False)
    keluhan = db.Column(db.String(500), nullable=False)
    is_darurat = db.Column(db.Boolean, default=False, nullable=False)
    waktu_daftar = db.Column(db.String(30), nullable=False)
    status = db.Column(db.String(20), nullable=False, default='waiting')
    tanggal = db.Column(db.String(10), nullable=False)

    def to_dict(self):
        return {
            'nomor_antrian': self.nomor_antrian,
            'nama': self.nama,
            'nik': self.nik,
            'umur': self.umur,
            'jalur': self.jalur,
            'poli': normalize_poli_label(self.poli),
            'keluhan': self.keluhan,
            'is_darurat': self.is_darurat,
            'waktu_daftar': self.waktu_daftar,
            'status': self.status,
            'tanggal': self.tanggal
        }

class User(db.Model, UserMixin):
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(80), unique=True, nullable=False)
    password_hash = db.Column(db.String(200), nullable=False)
    role = db.Column(db.String(20), default='admin')

    def set_password(self, password):
        self.password_hash = generate_password_hash(password)

    def check_password(self, password):
        return check_password_hash(self.password_hash, password)


class PoliConfig(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    poli_name = db.Column(db.String(80), unique=True, nullable=False)
    kode = db.Column(db.String(20), nullable=False)
    kuota_max = db.Column(db.Integer, nullable=False)
    waktu_per_pasien = db.Column(db.Integer, nullable=False)


class JalurConfig(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    jalur = db.Column(db.String(80), unique=True, nullable=False)
    kuota_max = db.Column(db.Integer, nullable=False)


@login_manager.user_loader
def load_user(user_id):
    return User.query.get(int(user_id))


def get_all_poli_configs():
    allowed_poli = set(DATA_ANTREAN.keys())
    return {conf.poli_name: {
        'kode': conf.kode,
        'kuota_max': conf.kuota_max,
        'waktu_per_pasien': conf.waktu_per_pasien
    } for conf in PoliConfig.query.filter(PoliConfig.poli_name.in_(allowed_poli)).all()}


def get_poli_config(poli_name):
    return PoliConfig.query.filter_by(poli_name=poli_name).first()


def save_default_configs():
    for poli_name, config in DATA_ANTREAN.items():
        existing = PoliConfig.query.filter_by(poli_name=poli_name).first()
        if not existing:
            existing = PoliConfig(
                poli_name=poli_name,
                kode=config['kode'],
                kuota_max=config['kuota_max'],
                waktu_per_pasien=config['waktu_per_pasien']
            )
            db.session.add(existing)
        else:
            # Ensure existing config matches defaults (update if changed)
            changed = False
            if existing.kode != config['kode']:
                existing.kode = config['kode']
                changed = True
            if existing.kuota_max != config['kuota_max']:
                existing.kuota_max = config['kuota_max']
                changed = True
            if existing.waktu_per_pasien != config['waktu_per_pasien']:
                existing.waktu_per_pasien = config['waktu_per_pasien']
                changed = True
            if changed:
                logger.info(f"Updated PoliConfig for {poli_name} to defaults")
    for jalur, kuota_max in KUOTA_JALUR.items():
        existing = JalurConfig.query.filter_by(jalur=jalur).first()
        if not existing:
            db.session.add(JalurConfig(jalur=jalur, kuota_max=kuota_max))
        else:
            if existing.kuota_max != kuota_max:
                existing.kuota_max = kuota_max
                logger.info(f"Updated JalurConfig for {jalur} to {kuota_max}")
    db.session.commit()


with app.app_context():
    db.create_all()
    save_default_configs()
    if not User.query.filter_by(username='dokter').first():
        u = User(username='dokter')
        u.set_password('admin123')
        db.session.add(u)
        db.session.commit()
        logger.info('Default admin user created (dokter)')

# ====================================
# VALIDASI & LOGIKA ANTREAN
# ====================================

def normalize_text(value, max_length=250):
    if value is None:
        return ''
    text = str(value).strip()
    return text[:max_length]


def parse_time_hm(time_str):
    """Parse HH:MM into (hour, minute)."""
    try:
        parts = str(time_str).split(':')
        h = int(parts[0])
        m = int(parts[1]) if len(parts) > 1 else 0
        return h, m
    except Exception:
        return 13, 30


def is_after_cutoff(now=None):
    """Return True if current server time is at or after CUT_OFF_TIME.

    Registration is allowed only when server time is strictly before the cut-off.
    """
    if now is None:
        now = datetime.now()
    try:
        h, m = parse_time_hm(CUT_OFF_TIME)
        cutoff = now.replace(hour=h, minute=m, second=0, microsecond=0)
        return now >= cutoff
    except Exception:
        return False


def is_valid_nik(nik):
    return isinstance(nik, str) and nik.isdigit() and len(nik) == 16


def is_valid_jalur(jalur):
    return isinstance(jalur, str) and jalur in ALLOWED_JALUR


def is_valid_name(nama):
    if not isinstance(nama, str):
        return False
    value = nama.strip()
    if len(value) < 4 or len(re.sub(r'\s+', '', value)) < 3:
        return False
    return not value.isdigit()


def assign_poli_tujuan(umur, is_darurat):
    if is_darurat:
        return 'IGD'
    if umur > 50:
        return 'Poli Lansia'
    if umur < 19:
        return 'Poli Anak'
    return 'Poli Umum'


def build_keluhan_string(keluhan_input):
    if isinstance(keluhan_input, str):
        keluhan = [keluhan_input.strip()]
    elif isinstance(keluhan_input, list):
        keluhan = [str(item).strip() for item in keluhan_input if str(item).strip()]
    else:
        keluhan = []

    keluhan = [item for item in keluhan if item]
    if not keluhan:
        return 'Tidak ada keluhan'

    keluhan_str = ', '.join(keluhan)
    return keluhan_str[:MAX_KELUHAN_LENGTH]


def validate_registration_payload(payload):
    errors = []
    if not is_valid_nik(payload.get('nik')):
        errors.append('NIK harus tepat 16 digit angka.')
    if not is_valid_name(payload.get('nama')):
        errors.append('Nama wajib diisi dan minimal 4 karakter.')
    try:
        umur = int(payload.get('umur', 0))
        if umur <= 0 or umur > 120:
            errors.append('Umur harus angka valid antara 1 sampai 120.')
    except (TypeError, ValueError):
        errors.append('Umur harus angka bulat yang benar.')
    if not is_valid_jalur(payload.get('jalur')):
        errors.append('Pilih jalur pasien yang valid.')
    return errors


def has_nik_registered_today(nik):
    if not is_valid_nik(nik):
        return False
    return QueueItem.query.filter_by(nik=nik, tanggal=hari_ini()).first() is not None


def build_response_payload(record, estimasi_tunggu, pesan_khusus):
    return {
        'sukses': True,
        'nomor_antrian': record.nomor_antrian,
        'nama': record.nama,
        'umur': record.umur,
        'waktu_daftar': record.waktu_daftar,
        'poli': record.poli,
        'jalur': record.jalur,
        'keluhan': record.keluhan,
        'is_darurat': record.is_darurat,
        'estimasi': estimasi_tunggu,
        'pesan_khusus': pesan_khusus,
    }


def get_next_nomor_antrian(prefix):
    """Generate a globally unique nomor_antrian for the given prefix."""
    if not prefix:
        return 'UNKNOWN-001'
    highest = 0
    for item in QueueItem.query.filter(QueueItem.nomor_antrian.like(f'{prefix}-%')).all():
        try:
            suffix = item.nomor_antrian.rsplit('-', 1)[1]
            index = int(suffix)
            highest = max(highest, index)
        except Exception:
            continue
    return f"{prefix}-{highest + 1:03d}"


def hari_ini():
    return datetime.now().strftime('%Y-%m-%d')


def today_items():
    return QueueItem.query.filter_by(tanggal=hari_ini())


def hitung_kuota():
    total = today_items().filter(QueueItem.status != 'selesai', QueueItem.status != 'batal').count()
    return {
        'total': total,
        'umum': today_items().filter(QueueItem.poli == 'Poli Umum', QueueItem.status != 'selesai', QueueItem.status != 'batal').count(),
        'anak': today_items().filter(QueueItem.poli == 'Poli Anak', QueueItem.status != 'selesai', QueueItem.status != 'batal').count(),
        'lansia': today_items().filter(QueueItem.poli == 'Poli Lansia', QueueItem.status != 'selesai', QueueItem.status != 'batal').count(),
        'igd': today_items().filter(QueueItem.poli.in_(IGD_POLI_NAMES), QueueItem.status != 'selesai', QueueItem.status != 'batal').count()
    }


def get_poli_today_total(poli):
    if poli == 'IGD':
        return today_items().filter(QueueItem.poli.in_(IGD_POLI_NAMES), QueueItem.status != 'batal').count()
    return today_items().filter(QueueItem.poli == poli, QueueItem.status != 'batal').count()


def get_poli_current_nomor(poli):
    if poli == 'IGD':
        query = today_items().filter(QueueItem.poli.in_(IGD_POLI_NAMES), QueueItem.status.in_(['dirawat', 'selesai']))
    else:
        query = today_items().filter(QueueItem.poli == poli, QueueItem.status.in_(['called', 'selesai']))
    latest = query.order_by(QueueItem.id).all()
    return latest[-1].nomor_antrian if latest else '-'


def get_poli_active_waiting(poli):
    if poli == 'IGD':
        return today_items().filter(QueueItem.poli.in_(IGD_POLI_NAMES), QueueItem.status != 'selesai', QueueItem.status != 'batal').count()
    return today_items().filter(QueueItem.poli == poli, QueueItem.status != 'selesai', QueueItem.status != 'batal').count()


def get_igd_dirawat_count():
    return today_items().filter(QueueItem.poli.in_(IGD_POLI_NAMES), QueueItem.status == 'dirawat').count()


def load_poli_keys():
    return [config.poli_name for config in PoliConfig.query.order_by(PoliConfig.id).all()]


def hitung_kuota_poli():
    result = {}
    for poli_name, config in get_all_poli_configs().items():
        # Count current usage for the poli today, excluding canceled entries.
        if poli_name == 'IGD':
            terpakai = today_items().filter(QueueItem.poli.in_(IGD_POLI_NAMES), QueueItem.status == 'dirawat').count()
        else:
            terpakai = today_items().filter(QueueItem.poli == poli_name, QueueItem.status != 'batal').count()
        sisa = max(0, config['kuota_max'] - terpakai)
        percent = int((sisa / config['kuota_max']) * 100) if config['kuota_max'] > 0 else 0
        result[poli_name] = {
            'kuota_max': config['kuota_max'],
            'terpakai': terpakai,
            'sisa': sisa,
            'percent': percent,
            'penuh': sisa <= 0
        }
    return result


def hitung_kuota_jalur():
    result = {}
    for jalur_name, kuota_max in KUOTA_JALUR.items():
        terpakai = today_items().filter(QueueItem.jalur == jalur_name, QueueItem.status != 'batal').count()
        sisa = max(0, kuota_max - terpakai)
        percent = int((terpakai / kuota_max) * 100) if kuota_max > 0 else 0
        result[jalur_name] = {
            'kuota_max': kuota_max,
            'terpakai': terpakai,
            'sisa': sisa,
            'percent': percent,
            'penuh': sisa <= 0
        }
    return result

# ====================================
# RESET ANTREAN HARIAN
# ====================================
@scheduler.task('cron', id='reset_antrean_harian', hour=0, minute=0)
def reset_antrean_harian():
    today = hari_ini()
    QueueItem.query.filter(QueueItem.tanggal != today).delete()
    db.session.commit()

# ====================================
# HALAMAN PASIEN
# ====================================
@app.route('/')
def dashboard():
    status = {
        'umum': get_poli_active_waiting('Poli Umum'),
        'anak': get_poli_active_waiting('Poli Anak'),
        'lansia': get_poli_active_waiting('Poli Lansia')
    }
    igd_active = get_igd_dirawat_count()
    igd_max = 5
    igd_remaining = max(0, igd_max - igd_active)
    kuota_poli = hitung_kuota_poli()
    return render_template(
        'dashboard.html',
        status=status,
        igd_active=igd_active,
        igd_remaining=igd_remaining,
        igd_max=igd_max,
        kuota_poli=kuota_poli,
        cut_off_time=CUT_OFF_TIME,
        online_open_time=ONLINE_OPEN_TIME,
        office_close_time=OFFICE_CLOSE_TIME
    )

# ====================================
# HALAMAN RIWAYAT PENGGUNA
# ====================================
@app.route('/riwayat')
def riwayat():
    return render_template('riwayat.html')

# ====================================
# HALAMAN JADWAL DOKTER
# ====================================
@app.route('/jadwal-dokter')
def jadwal_dokter():
    return render_template('jadwal_dokter.html')

# ====================================
# LOGIN ADMIN
# ====================================
@app.route('/login', methods=['GET', 'POST'])
def login():
    if request.method == 'POST':
        username = request.form.get('username')
        password = request.form.get('password')
        user = User.query.filter_by(username=username).first()
        if user and user.check_password(password):
            login_user(user)
            return redirect('/admin')
        return render_template('login.html', error='Username atau password salah')
    return render_template('login.html')

# ====================================
# LOGOUT
# ====================================
@app.route('/logout')
@login_required
def logout():
    logout_user()
    return redirect('/login')

# ====================================
# DASHBOARD ADMIN
# ====================================
@app.route('/admin')
@login_required
def admin():
    if getattr(current_user, 'role', 'admin') != 'admin':
        return redirect('/login')
    kuota = hitung_kuota()
    antrean = [item.to_dict() for item in today_items().filter(QueueItem.status != 'selesai', QueueItem.status != 'batal').order_by(QueueItem.id).all()]
    antrean.sort(key=lambda p: (0 if 'IGD' in p['poli'] else 1, 0 if p['is_darurat'] else 1))
    return render_template('admin_dashboard.html', kuota=kuota, antrean=antrean, cut_off_time=CUT_OFF_TIME)

@app.route('/api/admin/queue', methods=['GET'])
@login_required
def admin_queue():
    if getattr(current_user, 'role', 'admin') != 'admin':
        return jsonify({'sukses': False, 'msg': 'Harus login admin'})
    kuota = hitung_kuota()
    antrean = [item.to_dict() for item in today_items().filter(QueueItem.status != 'selesai', QueueItem.status != 'batal').order_by(QueueItem.id).all()]
    antrean.sort(key=lambda p: (0 if 'IGD' in p['poli'] else 1, 0 if p['is_darurat'] else 1))
    return jsonify({'sukses': True, 'kuota': kuota, 'antrean': antrean})


@app.route('/api/admin/history', methods=['GET'])
@login_required
def admin_history():
    if getattr(current_user, 'role', 'admin') != 'admin':
        return jsonify({'sukses': False, 'msg': 'Harus login admin'}), 401
    nomor = request.args.get('nomor', '').strip()
    status = request.args.get('status', '').strip()
    poli = request.args.get('poli', '').strip()
    jalur = request.args.get('jalur', '').strip()
    from_date = request.args.get('from', '').strip()
    to_date = request.args.get('to', '').strip()

    try:
        limit = min(200, max(10, int(request.args.get('limit', 30))))
    except ValueError:
        limit = 30

    query = QueueItem.query
    if nomor:
        query = query.filter(QueueItem.nomor_antrian.contains(nomor))
    if status:
        query = query.filter_by(status=status)
    if poli:
        if poli == 'IGD':
            query = query.filter(QueueItem.poli.in_(IGD_POLI_NAMES))
        else:
            query = query.filter_by(poli=poli)
    if jalur:
        query = query.filter_by(jalur=jalur)
    if from_date:
        query = query.filter(QueueItem.tanggal >= from_date)
    if to_date:
        query = query.filter(QueueItem.tanggal <= to_date)
    if not from_date and not to_date:
        query = query.filter(QueueItem.tanggal == hari_ini())

    items = query.order_by(QueueItem.id.desc()).limit(limit).all()
    history = [it.to_dict() for it in items]
    return jsonify({'sukses': True, 'history': history})


@app.route('/api/riwayat/user', methods=['GET'])
def riwayat_user():
    nik = normalize_text(request.args.get('nik', ''), 16)
    if not nik:
        return jsonify({'sukses': False, 'msg': 'NIK diperlukan untuk mencari riwayat'})
    if not is_valid_nik(nik):
        return jsonify({'sukses': False, 'msg': 'NIK harus 16 digit angka'}), 400

    record = QueueItem.query.filter_by(nik=nik, tanggal=hari_ini()).order_by(QueueItem.id.desc()).first()
    if not record:
        return jsonify({'sukses': False, 'msg': 'Riwayat antrean tidak ditemukan untuk NIK ini'})

    return jsonify({'sukses': True, 'history': record.to_dict()})

# ====================================
# API STATUS ANTREAN
# ====================================
@app.route('/api/status_all', methods=['GET'])
def get_status_all():
    res = {}
    for poli_name, target in get_all_poli_configs().items():
        sekarang_nomor = get_poli_current_nomor(poli_name)
        total_registered = get_poli_today_total(poli_name)
        active_waiting = get_poli_active_waiting(poli_name)
        dirawat_count = get_igd_dirawat_count() if poli_name == 'IGD' else 0
        res[poli_name] = {
            'sekarang': sekarang_nomor,
            'waiting': active_waiting,
            'dirawat': dirawat_count,
            'max': target['kuota_max'],
            'sisa': max(0, target['kuota_max'] - (dirawat_count if poli_name == 'IGD' else total_registered)),
            'registered': total_registered
        }
    return jsonify(res)

# ====================================
# API STATUS KUOTA JALUR
# ====================================
@app.route('/api/kuota_status', methods=['GET'])
def kuota_status():
    # Return combined quota data for both POLI and JALUR.
    poli_quota = hitung_kuota_poli()
    jalur_quota = hitung_kuota_jalur()
    # Preserve legacy top-level POLI and JALUR keys for existing frontend consumers.
    result = {**poli_quota, **jalur_quota}
    result['poli'] = poli_quota
    result['jalur'] = jalur_quota
    return jsonify(result)

# ====================================
# PENDAFTARAN PASIEN
# ====================================
@app.route('/api/daftar', methods=['POST'])
def proses_pendaftaran():
    # Server-side cut-off check: block registrations at/after CUT_OFF_TIME
    if is_after_cutoff():
        return jsonify({'sukses': False, 'msg': 'Pendaftaran antrean online hari ini telah ditutup'}), 400

    req = request.get_json(silent=True) or {}
    nama = normalize_text(req.get('nama'), MAX_NAMA_LENGTH)
    nik = normalize_text(req.get('nik'), 16)
    jalur = normalize_text(req.get('jalur'), 20)
    is_darurat = bool(req.get('is_darurat', False))

    try:
        umur = int(req.get('umur', 0))
    except (TypeError, ValueError):
        umur = 0

    keluhan_list = req.get('keluhan', [])
    keluhan_str = build_keluhan_string(keluhan_list)

    validation_errors = validate_registration_payload({
        'nik': nik,
        'nama': nama,
        'umur': umur,
        'jalur': jalur
    })
    if validation_errors:
        return jsonify({'sukses': False, 'msg': validation_errors[0]}), 400

    if has_nik_registered_today(nik):
        return jsonify({
            'sukses': False,
            'msg': 'NIK sudah digunakan untuk pendaftaran hari ini. Silakan daftar lagi besok dengan NIK yang sama atau gunakan NIK selain hari ini.'
        }), 400

    poli_tujuan = assign_poli_tujuan(umur, is_darurat)
    target = get_poli_config(poli_tujuan)
    if not target:
        target = DATA_ANTREAN.get(poli_tujuan)
    if not target:
        return jsonify({'sukses': False, 'msg': 'Poli tujuan tidak valid.'}), 400

    total_registered = get_poli_today_total(poli_tujuan)

    if is_darurat:
        dirawat_count = get_igd_dirawat_count()
        if dirawat_count >= 5:
            return jsonify({
                'sukses': False,
                'msg': 'IGD Penuh Sementara\nSaat ini semua ranjang IGD Puskesmas Bina Sehat sedang terisi penuh.\nUntuk kondisi darurat/gawat darurat, silakan langsung datang ke IGD RSUD terdekat 24 jam atau hubungi 112/119.'
            }), 400
        status = 'waiting'
        estimasi_tunggu = 'Sedang menunggu tindakan IGD'
        pesan_khusus = 'KONDISI DARURAT: mohon tunggu hingga pasien dipanggil untuk masuk ruang IGD.'
    else:
        status = 'waiting'
        if total_registered >= target.kuota_max if hasattr(target, 'kuota_max') else target['kuota_max']:
            return jsonify({'sukses': False, 'msg': f'Kuota {poli_tujuan} hari ini sudah penuh. Silakan daftar besok.'}), 400
        current_called = today_items().filter_by(poli=poli_tujuan, status='called').count()
        pasien_di_depan = max(0, total_registered - current_called)
        waktu_per_pasien = target.waktu_per_pasien if hasattr(target, 'waktu_per_pasien') else target['waktu_per_pasien']
        estimasi_tunggu = f'± {pasien_di_depan * waktu_per_pasien} Menit'
        pesan_khusus = 'Silakan tunggu hingga dipanggil.'

    nomor_baru = get_next_nomor_antrian(target.kode if hasattr(target, 'kode') else target['kode'])
    waktu_daftar = datetime.now().strftime('%d-%m-%Y %H:%M:%S')

    antrean_record = QueueItem(
        nomor_antrian=nomor_baru,
        nama=nama,
        nik=nik,
        umur=umur,
        jalur=jalur,
        poli=poli_tujuan,
        keluhan=keluhan_str,
        is_darurat=is_darurat,
        waktu_daftar=waktu_daftar,
        status=status,
        tanggal=hari_ini()
    )
    db.session.add(antrean_record)
    try:
        db.session.commit()
    except IntegrityError as err:
        db.session.rollback()
        logger.warning('Gagal menyimpan antrean karena nomor antrean ganda: %s', err)
        # Retry once with fresh nomor_antrian in case of concurrent requests
        nomor_baru = get_next_nomor_antrian(target.kode if hasattr(target, 'kode') else target['kode'])
        retry_record = QueueItem(
            nomor_antrian=nomor_baru,
            nama=nama,
            nik=nik,
            umur=umur,
            jalur=jalur,
            poli=poli_tujuan,
            keluhan=keluhan_str,
            is_darurat=is_darurat,
            waktu_daftar=waktu_daftar,
            status=status,
            tanggal=hari_ini()
        )
        db.session.add(retry_record)
        try:
            db.session.commit()
        except Exception as err2:
            db.session.rollback()
            logger.exception('Gagal menyimpan antrean setelah retry: %s', err2)
            return jsonify({'sukses': False, 'msg': 'Terjadi masalah server saat menyimpan data antrean. Silakan coba lagi.'}), 500
        return jsonify(build_response_payload(retry_record, estimasi_tunggu, pesan_khusus))
    except Exception as err:
        db.session.rollback()
        logger.exception('Gagal menyimpan antrean: %s', err)
        return jsonify({'sukses': False, 'msg': 'Terjadi masalah server saat menyimpan data antrean.'}), 500

    return jsonify(build_response_payload(antrean_record, estimasi_tunggu, pesan_khusus))

# ====================================
# CEK POSISI ANTREAN
# ====================================
@app.route('/api/cek_posisi/<nomor>')
def cek_posisi(nomor):
    try:
        prefix, angka_str = nomor.rsplit('-', 1)
        angka = int(angka_str)
        for poli, data in DATA_ANTREAN.items():
            if data['kode'] == prefix:
                current_nomor = get_poli_current_nomor(poli)
                current_index = 0
                if current_nomor != '-':
                    _, current_str = current_nomor.rsplit('-', 1)
                    current_index = int(current_str)
                if angka < current_index:
                    status = 'Sudah selesai'
                    sisa = 0
                elif angka == current_index:
                    status = 'Sedang dipanggil'
                    sisa = 0
                else:
                    status = 'Menunggu antrean'
                    sisa = angka - current_index
                return jsonify({'sukses': True, 'status': status, 'sisa_orang': sisa})
    except Exception:
        pass
    return jsonify({'sukses': False, 'msg': 'Nomor tidak valid'})

# ====================================
# ADMIN PANGGIL ANTREAN
# ====================================
@app.route('/api/admin/panggil', methods=['POST'])
@login_required
def panggil_antrean():
    if getattr(current_user, 'role', 'admin') != 'admin':
        return jsonify({'sukses': False, 'msg': 'Harus login admin'})
    req = request.json or {}
    nomor = req.get('nomor_antrian')
    if not nomor:
        return jsonify({'sukses': False, 'msg': 'Nomor antrean tidak dikirim'})
    record = QueueItem.query.filter_by(nomor_antrian=nomor, tanggal=hari_ini()).first()
    if not record:
        return jsonify({'sukses': False, 'msg': 'Antrean tidak ditemukan'})
    if record.status == 'selesai':
        return jsonify({'sukses': False, 'msg': 'Pasien sudah selesai'})
    if record.status in ['waiting', 'skipped']:
        if record.poli.startswith('IGD'):
            current_dirawat = get_igd_dirawat_count()
            if current_dirawat >= 5:
                return jsonify({'sukses': False, 'msg': 'Semua kamar IGD sudah terisi. Selesaikan pasien terlebih dahulu sebelum memindahkan pasien berikutnya.'})
            record.status = 'dirawat'
        else:
            record.status = 'called'
        db.session.commit()
    return jsonify({'sukses': True, 'nomor_antrian': record.nomor_antrian, 'poli': record.poli, 'nama': record.nama})

@app.route('/api/cek_dokter', methods=['POST'])
@login_required
def cek_dokter():
    if getattr(current_user, 'role', 'admin') != 'admin':
        return jsonify({'sukses': False, 'msg': 'Harus login admin'})
    req = request.json or {}
    nomor = req.get('nomor_antrian')
    if not nomor:
        return jsonify({'sukses': False, 'msg': 'Nomor antrean tidak dikirim'})
    record = QueueItem.query.filter_by(nomor_antrian=nomor, tanggal=hari_ini()).first()
    if not record:
        return jsonify({'sukses': False, 'msg': 'Antrean tidak ditemukan'})
    record.status = 'selesai'
    db.session.commit()
    return jsonify({'sukses': True})


@app.route('/api/admin/skip', methods=['POST'])
@login_required
def admin_skip():
    if getattr(current_user, 'role', 'admin') != 'admin':
        return jsonify({'sukses': False, 'msg': 'Harus login admin'}), 401
    req = request.json or {}
    nomor = req.get('nomor_antrian') or req.get('nomor')
    if not nomor:
        return jsonify({'sukses': False, 'msg': 'Nomor antrean tidak dikirim'})
    record = QueueItem.query.filter_by(nomor_antrian=nomor, tanggal=hari_ini()).first()
    if not record:
        return jsonify({'sukses': False, 'msg': 'Antrean tidak ditemukan'})
    record.status = 'skipped'
    db.session.commit()
    return jsonify({'sukses': True})

@app.route('/api/admin/buang', methods=['POST'])
@login_required
def admin_buang():
    if getattr(current_user, 'role', 'admin') != 'admin':
        return jsonify({'sukses': False, 'msg': 'Harus login admin'}), 401
    req = request.json or {}
    nomor = req.get('nomor_antrian') or req.get('nomor')
    if not nomor:
        return jsonify({'sukses': False, 'msg': 'Nomor antrean tidak dikirim'})
    record = QueueItem.query.filter_by(nomor_antrian=nomor, tanggal=hari_ini()).first()
    if not record:
        return jsonify({'sukses': False, 'msg': 'Antrean tidak ditemukan'})
    record.status = 'batal'
    db.session.commit()
    return jsonify({'sukses': True})


# Admin: get and update Poli configurations
@app.route('/api/admin/poli_configs', methods=['GET'])
@login_required
def admin_poli_configs():
    if getattr(current_user, 'role', 'admin') != 'admin':
        return jsonify({'sukses': False, 'msg': 'Harus login admin'}), 401
    configs = PoliConfig.query.order_by(PoliConfig.poli_name).all()
    data = [{'poli_name': c.poli_name, 'kode': c.kode, 'kuota_max': c.kuota_max, 'waktu_per_pasien': c.waktu_per_pasien} for c in configs]
    return jsonify({'sukses': True, 'configs': data})


@app.route('/api/admin/poli_update', methods=['POST'])
@login_required
def admin_poli_update():
    if getattr(current_user, 'role', 'admin') != 'admin':
        return jsonify({'sukses': False, 'msg': 'Harus login admin'}), 401
    req = request.json or {}
    poli_name = req.get('poli_name')
    if not poli_name:
        return jsonify({'sukses': False, 'msg': 'Nama poli diperlukan'}), 400
    conf = PoliConfig.query.filter_by(poli_name=poli_name).first()
    if not conf:
        return jsonify({'sukses': False, 'msg': 'Konfigurasi poli tidak ditemukan'}), 404
    try:
        if 'kuota_max' in req:
            conf.kuota_max = int(req.get('kuota_max'))
        if 'waktu_per_pasien' in req:
            conf.waktu_per_pasien = int(req.get('waktu_per_pasien'))
        if 'kode' in req:
            conf.kode = str(req.get('kode'))
        db.session.commit()
        return jsonify({'sukses': True, 'msg': 'Konfigurasi poli diperbarui'})
    except Exception as e:
        db.session.rollback()
        return jsonify({'sukses': False, 'msg': 'Gagal memperbarui konfigurasi'}), 500

# ====================================
# JALANKAN SERVER
# ====================================
if __name__ == '__main__':
    if not app.debug or os.environ.get('WERKZEUG_RUN_MAIN') == 'true':
        scheduler.start()
    app.run(host='0.0.0.0', port=5000, debug=True)