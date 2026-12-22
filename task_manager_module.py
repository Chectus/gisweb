import os
import re
import io
import zipfile
import calendar
from datetime import datetime, timedelta
from flask import request, session, jsonify, send_file, url_for
from werkzeug.utils import secure_filename
from sqlalchemy import text
from openpyxl import Workbook
from openpyxl.styles import Font, Alignment, Border, Side

# --- КОНСТАНТЫ И СПРАВОЧНИКИ ---
DEFAULT_POSITION = 'Лаборант-исследователь лаборатории ЦМПиМПИ'
DEFAULT_DEPARTMENT = 'Лаборатория ЦМПиМПИ'
DEFAULT_BASE_ALLOWANCE = 10400.0
DEFAULT_EMPLOYER_NAME = 'Устинов Степан Андреевич'
DEFAULT_EMPLOYER_POSITION = 'Руководитель проекта'
DEFAULT_PROJECT_GOAL = (
    'Выполнение проекта "Разработка и внедрение цифровых методов прогноза '
    'и мониторинга полезных ископаемых" в рамках СТП "Металлы будущего" '
    'программы развития "Приоритет-2030"'
)

MONTHS_RU = {
    1: 'январь', 2: 'февраль', 3: 'март', 4: 'апрель',
    5: 'май', 6: 'июнь', 7: 'июль', 8: 'август',
    9: 'сентябрь', 10: 'октябрь', 11: 'ноябрь', 12: 'декабрь'
}

COMPLEXITY_LABELS = {
    0.5: 'Лёгкая (x0.5)',
    1.0: 'Стандартная (x1.0)',
    1.5: 'Сложная (x1.5)',
    2.0: 'Критическая (x2.0)',
}

TRANSLIT_MAP = {
    'а': 'a', 'б': 'b', 'в': 'v', 'г': 'g', 'д': 'd', 'е': 'e', 'ё': 'e',
    'ж': 'zh', 'з': 'z', 'и': 'i', 'й': 'y', 'к': 'k', 'л': 'l', 'м': 'm',
    'н': 'n', 'о': 'o', 'п': 'p', 'р': 'r', 'с': 's', 'т': 't', 'у': 'u',
    'ф': 'f', 'х': 'h', 'ц': 'ts', 'ч': 'ch', 'ш': 'sh', 'щ': 'sch',
    'ъ': '', 'ы': 'y', 'ь': '', 'э': 'e', 'ю': 'yu', 'я': 'ya'
}

KNOWN_EXTENSIONS = {
    'pdf', 'doc', 'docx', 'xls', 'xlsx', 'ppt', 'pptx', 'txt', 'csv', 'rtf',
    'png', 'jpg', 'jpeg', 'gif', 'webp', 'bmp', 'tif', 'tiff', 'svg',
    'zip', 'rar', '7z', 'tar', 'gz', 'geojson', 'json', 'kml', 'kmz',
    'shp', 'dbf', 'shx', 'prj', 'gpkg', 'qgz', 'qgs', 'py', 'sql', 'md', 'html'
}


# --- ФИКС ИМЁН И РАСШИРЕНИЙ ФАЙЛОВ ---
def make_safe_filename(original_name):
    """Транслитерирует кириллицу и гарантированно сохраняет точку перед расширением."""
    raw = os.path.basename(original_name or '').strip()
    stem, ext = os.path.splitext(raw)
    translit = ''.join(TRANSLIT_MAP.get(ch.lower(), ch) for ch in stem)
    safe_stem = secure_filename(translit).strip('._') or 'report_file'
    clean_ext = re.sub(r'[^a-zA-Z0-9]', '', ext).lower()
    return f"{safe_stem}.{clean_ext}" if clean_ext else safe_stem


def repair_broken_download_name(filename):
    """Чинит имена старых сломанных файлов вида '..._png' / '..._pdf' -> '....png' / '....pdf'."""
    if not filename:
        return 'attachment'
    _, ext = os.path.splitext(filename)
    if ext and len(ext) <= 10:
        return filename
    m = re.match(r'^(.+)_([a-zA-Z0-9]{2,8})$', filename)
    if m and m.group(2).lower() in KNOWN_EXTENSIONS:
        return f"{m.group(1)}.{m.group(2).lower()}"
    return filename


# --- МАТЕМАТИКА КОЭФФИЦИЕНТОВ И СРЕДНЕГО БАЛЛА ---
def get_complexity_label(val):
    try:
        v = float(val or 1.0)
    except (TypeError, ValueError):
        v = 1.0
    if v in COMPLEXITY_LABELS:
        return COMPLEXITY_LABELS[v]
    if v <= 0.75:
        return f'Лёгкая (x{v:g})'
    if v <= 1.25:
        return f'Стандартная (x{v:g})'
    if v <= 1.75:
        return f'Сложная (x{v:g})'
    return f'Критическая (x{v:g})'


def calc_timeliness_coef(deadline, submitted_at, revision_count=0):
    """
    Коэффициент своевременности и доработок:
    - Досрочно (>= 24ч до дедлайна) и 0 доработок: 1.05 (+5%)
    - В срок / без дедлайна: 1.00
    - Опоздание <= 24ч: 0.90 | 1-3д: 0.80 | 3-7д: 0.65 | >7д: 0.50
    - Каждый возврат на доработку: -0.05 (минимум 0.40)
    """
    revs = max(0, int(revision_count or 0))
    rev_penalty = round(revs * 0.05, 2)
    if not deadline or not submitted_at:
        coef = max(0.40, round(1.0 - rev_penalty, 2))
        reason = 'Без дедлайна' if revs == 0 else f'Без дедлайна (доработок: {revs})'
        return coef, 0.0, reason

    delta_h = (submitted_at - deadline).total_seconds() / 3600.0
    if delta_h <= -24.0 and revs == 0:
        base, reason = 1.05, 'Сдано досрочно (+5%)'
    elif delta_h <= 0:
        base, reason = 1.00, 'Сдано в срок'
    elif delta_h <= 24.0:
        base, reason = 0.90, 'Опоздание до 1 дня (-10%)'
    elif delta_h <= 72.0:
        base, reason = 0.80, 'Опоздание 1–3 дня (-20%)'
    elif delta_h <= 168.0:
        base, reason = 0.65, 'Опоздание 3–7 дней (-35%)'
    else:
        base, reason = 0.50, 'Опоздание более 7 дней (-50%)'

    coef = max(0.40, round(base - rev_penalty, 2))
    if revs > 0:
        reason += f', доработок: {revs} (-{int(rev_penalty * 100)}%)'
    return coef, round(max(0.0, delta_h), 1), reason


def calculate_final_score(raw_score, timeliness_coef):
    if raw_score is None:
        return None
    val = float(raw_score) * float(timeliness_coef if timeliness_coef is not None else 1.0)
    return round(min(10.0, max(0.0, val)), 2)


def compute_weighted_average(assignments):
    """Взвешенный средний балл: sum(final_score * complexity) / sum(complexity)."""
    w_sum = w_tot = raw_sum = 0.0
    raw_cnt = 0
    for a in assignments:
        if a.status != 'completed':
            continue
        fs = a.final_score if a.final_score is not None else a.score
        if fs is None:
            continue
        comp = float(a.task.complexity or 1.0) if a.task else 1.0
        w_sum += float(fs) * comp
        w_tot += comp
        if a.score is not None:
            raw_sum += float(a.score)
            raw_cnt += 1
    return (
        round(w_sum / w_tot, 2) if w_tot > 0 else 0.0,
        round(raw_sum / raw_cnt, 2) if raw_cnt > 0 else 0.0,
        round(w_sum, 2)
    )


def _in_period(a, p_start=None, p_end=None):
    if not p_start or not p_end:
        return True
    t = a.task
    if not t:
        return False
    dates = [d for d in (
        t.created_at.date() if t.created_at else None,
        t.deadline.date() if t.deadline else None,
        a.completed_at.date() if a.completed_at else None,
        a.submitted_at.date() if a.submitted_at else None,
    ) if d is not None]
    if not dates:
        return False
    if any(p_start <= d <= p_end for d in dates):
        return True
    s_d = t.created_at.date() if t.created_at else min(dates)
    e_d = t.deadline.date() if t.deadline else max(dates)
    return s_d <= p_end and e_d >= p_start


def build_user_analytics(user, all_assignments, p_start=None, p_end=None):
    """Полная аналитика и характеристика сотрудника."""
    items = [a for a in all_assignments if _in_period(a, p_start, p_end)]
    all_avg, _, _ = compute_weighted_average(all_assignments)
    p_avg, raw_avg, w_pts = compute_weighted_average(items)

    total = len(items)
    comp = [a for a in items if a.status == 'completed']
    on_time = [a for a in comp if not a.is_overdue]
    late = [a for a in comp if a.is_overdue]
    act_over = [a for a in items if a.status != 'completed' and a.is_overdue]
    pend = [a for a in items if a.status == 'pending']
    in_prog = [a for a in items if a.status == 'in_progress']
    in_rev = [a for a in items if a.status == 'review']

    unsat, good, excel = [], [], []
    for a in comp:
        fs = a.final_score if a.final_score is not None else a.score
        if fs is None:
            continue
        if fs < 5.0 or (a.score is not None and a.score <= 4):
            unsat.append(a)
        elif fs >= 8.5:
            excel.append(a)
        else:
            good.append(a)

    tot_revs = sum(int(a.revision_count or 0) for a in items)
    delays = [
        ((a.submitted_at or a.completed_at) - a.task.deadline).total_seconds() / 3600.0
        for a in late
        if a.task and a.task.deadline and (a.submitted_at or a.completed_at) and (a.submitted_at or a.completed_at) > a.task.deadline
    ]
    reacts = [
        (a.accepted_at - a.task.created_at).total_seconds() / 3600.0
        for a in items if a.accepted_at and a.task and a.task.created_at and a.accepted_at >= a.task.created_at
    ]
    on_time_rate = round(len(on_time) / len(comp) * 100.0, 1) if comp else 0.0
    comp_rate = round(len(comp) / total * 100.0, 1) if total else 0.0

    by_comp = {
        'easy': {'label': 'Лёгкие (≤0.75)', 'count': 0, 'completed': 0, '_s': []},
        'normal': {'label': 'Стандартные (1.0)', 'count': 0, 'completed': 0, '_s': []},
        'hard': {'label': 'Сложные (1.5)', 'count': 0, 'completed': 0, '_s': []},
        'critical': {'label': 'Критические (≥2.0)', 'count': 0, 'completed': 0, '_s': []},
    }
    for a in items:
        cv = float(a.task.complexity or 1.0) if a.task else 1.0
        bk = 'easy' if cv <= 0.75 else ('normal' if cv <= 1.25 else ('hard' if cv <= 1.75 else 'critical'))
        by_comp[bk]['count'] += 1
        if a.status == 'completed':
            by_comp[bk]['completed'] += 1
            fs = a.final_score if a.final_score is not None else a.score
            if fs is not None:
                by_comp[bk]['_s'].append(float(fs))
    for b in by_comp.values():
        sc = b.pop('_s')
        b['avg_score'] = round(sum(sc) / len(sc), 2) if sc else 0.0

    if total == 0:
        char = {'grade': 'N/A', 'title': 'Нет задач за период', 'color': 'gray', 'summary': 'За выбранный период задачи не назначались.'}
    elif not comp:
        if act_over:
            char = {'grade': 'D', 'title': 'Критическое отставание', 'color': 'red',
                    'summary': f'Нет завершённых задач из {total}, активных просрочек: {len(act_over)}.'}
        else:
            char = {'grade': 'N/A', 'title': 'Ожидает первых оценок', 'color': 'blue',
                    'summary': f'В работе/ожидании {total} задач(и), завершённых оценок пока нет.'}
    else:
        issues = []
        if act_over:
            issues.append(f'активные просрочки ({len(act_over)})')
        if late:
            issues.append(f'сдано с опозданием: {len(late)} из {len(comp)}')
        if unsat:
            issues.append(f'неудовлетворительных оценок: {len(unsat)}')
        if tot_revs >= 2:
            issues.append(f'частые доработки ({tot_revs} раз)')

        if p_avg >= 8.8 and on_time_rate >= 85 and not act_over and not unsat:
            g, tl, cl = 'A', 'Образцовый исполнитель', 'green'
            sm = f'Высокий взвешенный балл ({p_avg}/10), в срок сдано {on_time_rate}% задач, просрочек нет.'
        elif p_avg >= 7.0 and on_time_rate >= 65 and len(act_over) <= 1:
            g, tl, cl = 'B', 'Надёжный сотрудник', 'blue'
            sm = f'Стабильный результат ({p_avg}/10, в срок {on_time_rate}%).' + (f' Зоны роста: {", ".join(issues)}.' if issues else '')
        elif p_avg >= 5.0:
            g, tl, cl = 'C', 'Требует контроля', 'orange'
            sm = f'Средний балл {p_avg}/10 (до штрафов: {raw_avg}/10).' + (f' Проблемы: {", ".join(issues)}.' if issues else '')
        else:
            g, tl, cl = 'D', 'Систематические срывы', 'red'
            sm = f'Низкий взвешенный балл ({p_avg}/10).' + (f' Зафиксировано: {", ".join(issues)}.' if issues else '')
        char = {'grade': g, 'title': tl, 'color': cl, 'summary': sm}

    fmt = '%d.%m.%Y %H:%M'
    history = []
    for a in sorted(items, key=lambda x: (x.task.created_at if x.task and x.task.created_at else datetime.min), reverse=True):
        t = a.task
        if not t:
            continue
        dh = 0.0
        if t.deadline:
            rt = (a.submitted_at or a.completed_at) if a.status == 'completed' else datetime.now()
            if rt and rt > t.deadline:
                dh = round((rt - t.deadline).total_seconds() / 3600.0, 1)
        history.append({
            'task_id': t.id, 'title': t.title, 'category': t.category or '',
            'complexity': float(t.complexity or 1.0), 'complexity_label': get_complexity_label(t.complexity),
            'status': a.status, 'visual_status': a.visual_status,
            'score': a.score, 'timeliness_coef': float(a.timeliness_coef if a.timeliness_coef is not None else 1.0),
            'final_score': a.final_score if a.final_score is not None else a.score,
            'revision_count': int(a.revision_count or 0), 'is_overdue': a.is_overdue, 'delay_hours': dh,
            'created_at': t.created_at.strftime(fmt) if t.created_at else None,
            'deadline': t.deadline.strftime(fmt) if t.deadline else None,
            'accepted_at': a.accepted_at.strftime(fmt) if a.accepted_at else None,
            'submitted_at': a.submitted_at.strftime(fmt) if a.submitted_at else None,
            'completed_at': a.completed_at.strftime(fmt) if a.completed_at else None,
            'reviewer_comment': a.reviewer_comment or ''
        })

    return {
        'profile': {
            'user_id': user.id, 'username': user.username, 'full_name': user.full_name or user.username,
            'position': user.position or DEFAULT_POSITION, 'department': user.department or DEFAULT_DEPARTMENT,
            'base_allowance': float(user.base_allowance if user.base_allowance is not None else DEFAULT_BASE_ALLOWANCE),
            'role': user.role_name, 'email': user.email
        },
        'scores': {
            'all_time_avg_score': all_avg, 'period_avg_score': p_avg, 'raw_avg_score': raw_avg,
            'coef_impact': round(p_avg - raw_avg, 2) if raw_avg > 0 else 0.0, 'weighted_points': w_pts
        },
        'counts': {
            'total_assigned': total, 'completed_total': len(comp), 'completed_on_time': len(on_time),
            'completed_late': len(late), 'active_overdue': len(act_over), 'pending_not_accepted': len(pend),
            'in_progress': len(in_prog), 'in_review': len(in_rev), 'unsatisfactory_count': len(unsat),
            'good_count': len(good), 'excellent_count': len(excel), 'total_revisions': tot_revs
        },
        'rates': {
            'on_time_rate': on_time_rate, 'completion_rate': comp_rate,
            'avg_delay_hours': round(sum(delays) / len(delays), 1) if delays else 0.0,
            'avg_reaction_hours': round(sum(reacts) / len(reacts), 1) if reacts else 0.0
        },
        'by_complexity': by_comp, 'character': char, 'tasks': history
    }


# --- ГЕНЕРАТОР EXCEL «ИНДИВИДУАЛЬНАЯ РАБОЧАЯ КАРТА» (1-В-1 ПО РЕФЕРЕНСУ) ---
def _box_border(ws, c1, r1, c2, r2, style='medium'):
    s = Side(style=style, color='000000')
    for r in range(r1, r2 + 1):
        for c in range(c1, c2 + 1):
            old = ws.cell(r, c).border
            ws.cell(r, c).border = Border(
                left=s if c == c1 else old.left, right=s if c == c2 else old.right,
                top=s if r == r1 else old.top, bottom=s if r == r2 else old.bottom
            )


def _thin_grid(ws, c1, r1, c2, r2):
    t = Side(style='thin', color='000000')
    b = Border(left=t, right=t, top=t, bottom=t)
    for r in range(r1, r2 + 1):
        for c in range(c1, c2 + 1):
            ws.cell(r, c).border = b


def generate_workcard_excel(
    user, assignments_for_month, year, month, base_allowance=None,
    employer_name=DEFAULT_EMPLOYER_NAME, employer_position=DEFAULT_EMPLOYER_POSITION,
    project_goal=None, include_uncompleted=True
):
    wb = Workbook()
    ws = wb.active
    ws.title = 'индивидуальная рабочая карта'

    ws.sheet_format.defaultRowHeight = 14.6
    ws.sheet_format.baseColWidth = 8
    ws.column_dimensions['I'].width = 12.53515625
    ws.column_dimensions['S'].width = 12.15234375

    ws.page_setup.orientation = ws.ORIENTATION_LANDSCAPE
    ws.page_setup.paperSize = ws.PAPERSIZE_A4
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 1
    ws.page_margins.left = ws.page_margins.right = 0.7
    ws.page_margins.top = ws.page_margins.bottom = 0.75
    ws.page_margins.header = ws.page_margins.footer = 0.3

    f_title = Font(name='Times New Roman', size=22, bold=True, color='000000')
    f_app = Font(name='Times New Roman', size=11, color='000000')
    f_sub = Font(name='Times New Roman', size=16, color='000000')
    f_reg = Font(name='Times New Roman', size=12, color='000000')
    f_bold = Font(name='Times New Roman', size=12, bold=True, color='000000')
    f_bi = Font(name='Times New Roman', size=12, bold=True, italic=True, color='000000')
    f_sm = Font(name='Times New Roman', size=8, color='000000')

    ac = Alignment(horizontal='center', vertical='center', wrap_text=True)
    al = Alignment(horizontal='left', vertical='center', wrap_text=True)
    ar = Alignment(horizontal='right', vertical='center', wrap_text=True)
    av = Alignment(vertical='center', wrap_text=True)
    money_fmt = '#,##0.00_ ;\\-#,##0.00\\ '
    med = Side(style='medium', color='000000')
    thin = Side(style='thin', color='000000')

    for r_i, h in {1: 27.0, 2: 27.65, 4: 21.0, 5: 15.0, 6: 15.75, 7: 15.45, 8: 27.75,
                   9: 15.0, 10: 15.0, 11: 15.75, 12: 15.0, 13: 61.95, 14: 46.95}.items():
        ws.row_dimensions[r_i].height = h

    ws.merge_cells('A1:F1')
    ws.merge_cells('G1:S1')
    ws.merge_cells('E2:O2')
    ws['E2'], ws['E2'].font, ws['E2'].alignment = 'Индивидуальная рабочая карта', f_title, ac
    ws.merge_cells('P2:S2')
    ws['P2'], ws['P2'].font, ws['P2'].alignment = 'Приложение 2', f_app, ar
    ws.merge_cells('A4:S4')
    ws['A4'] = f'Дата оценки показателей за {MONTHS_RU.get(int(month), str(month))} {year} г.'
    ws['A4'].font, ws['A4'].alignment = f_sub, ac

    allowance = float(
        base_allowance if base_allowance is not None
        else (user.base_allowance if getattr(user, 'base_allowance', None) is not None else DEFAULT_BASE_ALLOWANCE)
    )
    emp_name = (user.full_name or user.username).strip()
    emp_pos = (getattr(user, 'position', None) or DEFAULT_POSITION).strip()
    goal_txt = (project_goal or getattr(user, 'work_goal', None) or DEFAULT_PROJECT_GOAL).strip()

    for rng, c1, r1, c2, r2, val, fnt, nf in [
        ('B6:E8', 2, 6, 5, 8, 'Ф.И.О. Работника', f_reg, None),
        ('F6:I8', 6, 6, 9, 8, emp_name, f_bold, None),
        ('J6:L8', 10, 6, 12, 8, 'Базовая сумма для расчета надбавки без учета РК и ДВ, руб.', f_reg, None),
        ('N6:P8', 14, 6, 16, 8, 'Ф.И.О. работодателя', f_reg, None),
        ('Q6:S8', 17, 6, 19, 8, employer_name, f_bold, None),
        ('B9:E11', 2, 9, 5, 11, 'Должность работника', f_reg, None),
        ('F9:I11', 6, 9, 9, 11, emp_pos, f_bold, None),
        ('J9:L11', 10, 9, 12, 11, allowance, f_bold, money_fmt),
        ('N9:P11', 14, 9, 16, 11, 'Должность работодателя', f_reg, None),
        ('Q9:S11', 17, 9, 19, 11, employer_position, f_bold, None),
    ]:
        ws.merge_cells(rng)
        cell = ws.cell(r1, c1, val)
        cell.font, cell.alignment = fnt, ac
        if nf:
            cell.number_format = nf
        _box_border(ws, c1, r1, c2, r2, 'medium')

    _thin_grid(ws, 1, 13, 29, 14)
    for rng, coord, txt in [
        ('A13:A14', 'A13', '№ п/п'),
        ('B13:F14', 'B13', 'Цели работы подразделения'),
        ('G13:K14', 'G13', 'Показатели эффективности деятельности'),
        ('L13:R13', 'L13', 'Параметры показателей'),
        ('L14:M14', 'L14', 'Ед. изм.'),
        ('O14:P14', 'O14', 'Плановое значение показателя'),
        ('Q14:R14', 'Q14', 'Факт'),
        ('S13:U14', 'S13', 'Выполнение (%)'),
        ('V13:X14', 'V13', 'Сумма надбавки без учета РК и ДВ'),
        ('Y13:Z14', 'Y13', 'Итого % от суммы надбавки без учета РК и ДВ, %'),
        ('AA13:AC14', 'AA13', 'Сумма надбавки за выполнение показателя эффективности деятельности к распределению'),
    ]:
        ws.merge_cells(rng)
        ws[coord], ws[coord].font, ws[coord].alignment = txt, f_bold, ac
    ws['N14'], ws['N14'].font, ws['N14'].alignment = 'Вес (%)', f_bold, ac

    filtered = sorted(
        [a for a in assignments_for_month if a.task and (include_uncompleted or a.status == 'completed')],
        key=lambda x: (x.task.created_at or datetime.min, x.task.id)
    )
    rows_data = []
    if filtered:
        raw_w = [
            float(a.task.weight) if (getattr(a.task, 'weight', None) and float(a.task.weight) > 0)
            else float(getattr(a.task, 'complexity', 1.0) or 1.0)
            for a in filtered
        ]
        sum_w = sum(raw_w) or 1.0
        norm_w = [round(w / sum_w, 4) for w in raw_w]
        norm_w[-1] = round(norm_w[-1] + round(1.0 - sum(norm_w), 4), 4)
        for idx, (a, w_val) in enumerate(zip(filtered, norm_w), 1):
            t = a.task
            unit = (getattr(t, 'unit', None) or '%').strip()
            pv = float(t.plan_value) if (getattr(t, 'plan_value', None) and float(t.plan_value) > 0) else (100.0 if unit == '%' else 10.0)
            ef = getattr(a, 'fact_value', None)
            if ef is not None:
                fv = float(ef)
            elif a.status == 'completed':
                fs = a.final_score if a.final_score is not None else (a.score if a.score is not None else 10.0)
                fv = round(pv * (float(fs) / 10.0), 2)
            else:
                fv = 0.0
            rows_data.append({
                'num': idx, 'title': t.title, 'unit': unit, 'weight': w_val,
                'plan': int(pv) if pv.is_integer() else round(pv, 2),
                'fact': int(fv) if fv.is_integer() else round(fv, 2),
            })
    else:
        rows_data.append({'num': 1, 'title': 'Задачи за выбранный период отсутствуют', 'unit': '%', 'weight': 1.0, 'plan': 100, 'fact': 0})

    start_r = 15
    last_r = start_r + len(rows_data) - 1
    tot_r = last_r + 1
    _thin_grid(ws, 1, start_r, 29, tot_r)

    for off, it in enumerate(rows_data):
        r = start_r + off
        ws.row_dimensions[r].height = max(56.0, (max(1, len(it['title']) // 28 + 1)) * 18.0 + 18.0)
        for m_rng in [f'G{r}:K{r}', f'L{r}:M{r}', f'O{r}:P{r}', f'Q{r}:R{r}',
                      f'S{r}:U{r}', f'V{r}:X{r}', f'Y{r}:Z{r}', f'AA{r}:AC{r}']:
            ws.merge_cells(m_rng)
        for col_c, val, fnt, align, nf in [
            (f'A{r}', it['num'], f_bold, ac, None),
            (f'G{r}', it['title'], f_reg, al, None),
            (f'L{r}', it['unit'], f_bold, ac, None),
            (f'N{r}', it['weight'], f_bold, ac, '0%'),
            (f'O{r}', it['plan'], f_bold, ac, None),
            (f'Q{r}', it['fact'], f_bold, ac, None),
            (f'S{r}', f'=IF(O{r}>0,MIN(1,Q{r}/O{r}),0)', f_bold, ac, '0%'),
            (f'V{r}', f'=$J$9*N{r}', f_bold, ac, money_fmt),
            (f'Y{r}', f'=S{r}', f_bold, ac, '0%'),
            (f'AA{r}', f'=V{r}*Y{r}', f_bold, ac, money_fmt),
        ]:
            ws[col_c], ws[col_c].font, ws[col_c].alignment = val, fnt, align
            if nf:
                ws[col_c].number_format = nf

    ws.merge_cells(f'B{start_r}:F{tot_r}')
    ws[f'B{start_r}'], ws[f'B{start_r}'].font, ws[f'B{start_r}'].alignment = goal_txt, f_bold, ac

    ws.row_dimensions[tot_r].height = 24.75
    ws.merge_cells(f'G{tot_r}:Z{tot_r}')
    ws.merge_cells(f'AA{tot_r}:AC{tot_r}')
    ws[f'G{tot_r}'], ws[f'G{tot_r}'].font, ws[f'G{tot_r}'].alignment = 'Итого:', f_bold, ar
    ws[f'AA{tot_r}'] = f'=SUM(AA{start_r}:AC{last_r})'
    ws[f'AA{tot_r}'].font, ws[f'AA{tot_r}'].alignment, ws[f'AA{tot_r}'].number_format = f_bold, ac, money_fmt

    ws.row_dimensions[tot_r + 1].height = 24.75
    ws.row_dimensions[tot_r + 2].height = 17.25
    for idx_b, lbl in enumerate(['Показатели установлены', 'Показатели оценены']):
        sr = tot_r + 3 + idx_b * 5
        for o_i, hh in enumerate([15.9, 16.95, 15.45, 15.65]):
            ws.row_dimensions[sr + o_i].height = hh
        ws.merge_cells(f'D{sr}:G{sr}')
        ws[f'D{sr}'], ws[f'D{sr}'].font, ws[f'D{sr}'].alignment = lbl, f_bi, ac
        ws.merge_cells(f'I{sr}:K{sr}')
        ws[f'I{sr}'], ws[f'I{sr}'].font, ws[f'I{sr}'].alignment = 'Подпись работника', f_reg, ac
        ws.merge_cells(f'M{sr}:O{sr}')
        ws[f'M{sr}'].font = f_sm
        for ci in range(13, 16):
            ws.cell(sr, ci).border = Border(bottom=med)
        ws.merge_cells(f'R{sr}:U{sr}')
        ws[f'R{sr}'], ws[f'R{sr}'].font, ws[f'R{sr}'].alignment = 'Подпись работодателя:', f_reg, av
        ws.merge_cells(f'V{sr}:W{sr}')
        ws[f'V{sr}'].font = f_sm
        for ci in range(22, 24):
            ws.cell(sr, ci).border = Border(bottom=med)
        dr = sr + 2
        ws.merge_cells(f'I{dr}:J{dr}')
        ws[f'I{dr}'], ws[f'I{dr}'].font, ws[f'I{dr}'].alignment = 'Дата:', f_reg, av
        ws.merge_cells(f'K{dr}:L{dr}')
        for ci in range(11, 13):
            ws.cell(dr, ci).border = Border(bottom=thin)
        ws[f'R{dr}'], ws[f'R{dr}'].font, ws[f'R{dr}'].alignment = 'Дата:', f_reg, av
        ws.merge_cells(f'S{dr}:U{dr}')
        for ci in range(19, 22):
            ws.cell(dr, ci).border = Border(bottom=thin)

    out = io.BytesIO()
    wb.save(out)
    out.seek(0)
    return out


# --- ПАРСЕРЫ ДАТ ---
def parse_deadline(date_str):
    if not date_str or not str(date_str).strip():
        return None
    s = str(date_str).strip()
    for fmt in ('%Y-%m-%dT%H:%M', '%Y-%m-%d %H:%M', '%Y-%m-%d', '%d.%m.%Y'):
        try:
            dt = datetime.strptime(s, fmt)
            return dt.replace(hour=23, minute=59, second=59) if fmt in ('%Y-%m-%d', '%d.%m.%Y') else dt
        except ValueError:
            continue
    return None


def _parse_period(month_p=None, start_p=None, end_p=None):
    if start_p and end_p:
        ps = datetime.strptime(start_p, '%Y-%m-%d').date()
        pe = datetime.strptime(end_p, '%Y-%m-%d').date()
        return (pe, ps) if pe < ps else (ps, pe)
    if month_p and re.match(r'^\d{4}-\d{2}$', month_p):
        y, m = map(int, month_p.split('-'))
        return datetime(y, m, 1).date(), datetime(y, m, calendar.monthrange(y, m)[1]).date()
    return None, None


# =====================================================================
# РЕГИСТРАЦИЯ ВСЕХ РОУТОВ CRM, АНАЛИТИКИ И EXCEL НА ПРИЛОЖЕНИИ FLASK
# =====================================================================
def init_crm_routes(app, db, User, Role, Task, TaskAssignee, log_action, TASKS_UPLOAD_FOLDER):
    state = {'synced': False}

    def recalc_user_avg(user_id):
        u = db.session.get(User, user_id)
        if not u:
            return 0.0
        w_avg, _, _ = compute_weighted_average(TaskAssignee.query.filter_by(user_id=user_id).all())
        u.avg_score = w_avg
        return w_avg

    @app.before_request
    def ensure_multi_assignee_schema():
        """Безопасная авто-миграция: добавляет новые колонки без потери аккаунтов, паролей и задач."""
        if state['synced']:
            return
        try:
            db.create_all()
            is_pg = (db.engine.dialect.name == 'postgresql')
            f_type = 'DOUBLE PRECISION' if is_pg else 'FLOAT'
            cols = [
                ('users', 'position', 'VARCHAR(150)'),
                ('users', 'department', 'VARCHAR(100)'),
                ('users', 'work_goal', 'TEXT'),
                ('users', 'base_allowance', f'{f_type} DEFAULT 10400.0'),
                ('users', 'avg_score', f'{f_type} DEFAULT 0.0'),
                ('tasks', 'reviewer_comment', 'TEXT'),
                ('tasks', 'complexity', f'{f_type} DEFAULT 1.0'),
                ('tasks', 'category', 'VARCHAR(100)'),
                ('tasks', 'unit', "VARCHAR(30) DEFAULT '%'"),
                ('tasks', 'plan_value', f'{f_type} DEFAULT 100.0'),
                ('tasks', 'weight', f_type),
                ('task_assignees', 'final_score', f_type),
                ('task_assignees', 'timeliness_coef', f'{f_type} DEFAULT 1.0'),
                ('task_assignees', 'revision_count', 'INTEGER DEFAULT 0'),
                ('task_assignees', 'fact_value', f_type),
            ]
            for tbl, col, cdef in cols:
                try:
                    if is_pg:
                        db.session.execute(text(f"ALTER TABLE {tbl} ADD COLUMN IF NOT EXISTS {col} {cdef}"))
                    else:
                        ex = [r[1] for r in db.session.execute(text(f"PRAGMA table_info({tbl})")).fetchall()]
                        if col not in ex:
                            db.session.execute(text(f"ALTER TABLE {tbl} ADD COLUMN {col} {cdef}"))
                    db.session.commit()
                except Exception:
                    db.session.rollback()

            migrated, touched = False, set()
            for t in Task.query.all():
                if not t.assignments and t.assignee_id:
                    db.session.add(TaskAssignee(
                        task_id=t.id, user_id=t.assignee_id, status=t.status or 'pending',
                        score=t.score, final_score=float(t.score) if t.score is not None else None,
                        timeliness_coef=1.0, revision_count=0, employee_report=t.employee_report,
                        attachment_path=t.attachment_path, reviewer_comment=t.reviewer_comment,
                        accepted_at=t.accepted_at, submitted_at=t.submitted_at, completed_at=t.completed_at
                    ))
                    migrated = True
            for a in TaskAssignee.query.all():
                if a.status == 'completed' and a.score is not None and a.final_score is None:
                    c, _, _ = calc_timeliness_coef(a.task.deadline if a.task else None, a.submitted_at or a.completed_at, a.revision_count or 0)
                    a.timeliness_coef = c
                    a.final_score = calculate_final_score(a.score, c)
                    touched.add(a.user_id)
                    migrated = True
            if migrated:
                db.session.commit()
                for uid in touched:
                    recalc_user_avg(uid)
                db.session.commit()
            state['synced'] = True
        except Exception as e:
            db.session.rollback()
            print(f"[-] Предупреждение авто-синхронизации CRM: {e}")

    @app.route('/api/tasks/workers', methods=['GET'])
    def api_get_workers():
        if 'user_id' not in session:
            return jsonify({'status': 'error', 'message': 'Не авторизован'}), 401
        cu = db.session.get(User, session['user_id'])
        if not cu or not cu.can_assign:
            return jsonify({'status': 'error', 'message': 'Доступ запрещен'}), 403
        workers = User.query.join(Role).filter(Role.name != 'viewer').order_by(User.full_name.asc().nulls_last(), User.username.asc()).all()
        return jsonify({'status': 'success', 'workers': [{
            'id': w.id, 'username': w.username, 'full_name': w.full_name or w.username,
            'position': w.position or DEFAULT_POSITION, 'department': w.department or DEFAULT_DEPARTMENT,
            'base_allowance': float(w.base_allowance if w.base_allowance is not None else DEFAULT_BASE_ALLOWANCE),
            'avg_score': round(float(w.avg_score or 0.0), 2), 'role': w.role_name, 'email': w.email
        } for w in workers]})

    @app.route('/api/tasks/my', methods=['GET'])
    def api_get_my_tasks():
        if 'user_id' not in session:
            return jsonify({'status': 'error', 'message': 'Не авторизован'}), 401
        cu = db.session.get(User, session['user_id'])
        if not cu or cu.role_name == 'viewer':
            return jsonify({'status': 'error', 'message': 'Нет доступа к модулю задач'}), 403
        my_a = TaskAssignee.query.filter_by(user_id=cu.id).all()
        tids = [a.task_id for a in my_a]
        tasks = Task.query.filter(Task.id.in_(tids)).order_by(Task.created_at.desc()).all() if tids else []
        now = datetime.now()
        comp_a = [a for a in my_a if a.status == 'completed']
        comp_m = [a for a in comp_a if a.completed_at and a.completed_at.year == now.year and a.completed_at.month == now.month]
        w_avg, r_avg, tot_pts = compute_weighted_average(my_a)
        m_avg, _, m_pts = compute_weighted_average(comp_m)
        return jsonify({
            'status': 'success',
            'tasks': [t.to_dict(for_user_id=cu.id) for t in tasks],
            'stats': {
                'pending_count': sum(1 for a in my_a if a.status == 'pending'),
                'in_progress_count': sum(1 for a in my_a if a.status == 'in_progress'),
                'review_count': sum(1 for a in my_a if a.status == 'review'),
                'completed_count': len(comp_a),
                'overdue_count': sum(1 for a in my_a if a.status != 'completed' and a.is_overdue),
                'month_points': m_pts, 'month_avg_score': m_avg,
                'average_score': w_avg, 'raw_average_score': r_avg, 'total_weighted_points': tot_pts
            }
        })

    @app.route('/api/tasks/all', methods=['GET'])
    def api_get_all_tasks():
        if 'user_id' not in session:
            return jsonify({'status': 'error', 'message': 'Не авторизован'}), 401
        cu = db.session.get(User, session['user_id'])
        if not cu or not cu.can_assign:
            return jsonify({'status': 'error', 'message': 'Доступ только для руководства'}), 403
        q = Task.query
        aid = request.args.get('assignee_id')
        if aid and aid.isdigit():
            q = q.filter(Task.assignments.any(TaskAssignee.user_id == int(aid)))
        sf = request.args.get('status')
        if sf in ('pending', 'in_progress', 'review', 'completed'):
            q = q.filter_by(status=sf)
        cf = request.args.get('category', '').strip()
        if cf:
            q = q.filter_by(category=cf)
        tasks = q.order_by(Task.created_at.desc()).all()
        mf = request.args.get('month')
        if mf and re.match(r'^\d{4}-\d{2}$', mf):
            y, m = map(int, mf.split('-'))
            tasks = [t for t in tasks if any(d and d.year == y and d.month == m for d in (t.created_at, t.completed_at, t.deadline))]
        return jsonify({'status': 'success', 'tasks': [t.to_dict() for t in tasks]})

    @app.route('/api/tasks/create', methods=['POST'])
    def api_create_task():
        if 'user_id' not in session:
            return jsonify({'status': 'error', 'message': 'Не авторизован'}), 401
        cu = db.session.get(User, session['user_id'])
        if not cu or not cu.can_assign:
            return jsonify({'status': 'error', 'message': 'Нет прав назначать задачи'}), 403
        data = request.get_json() or {}
        title = data.get('title', '').strip()
        desc = data.get('description', '').strip()
        try:
            comp = max(0.25, min(3.0, round(float(data.get('complexity', 1.0)), 2)))
        except (ValueError, TypeError):
            comp = 1.0
        cat = (data.get('category') or '').strip() or None
        unit = (data.get('unit') or '%').strip()[:30] or '%'
        try:
            pv = float(data['plan_value']) if data.get('plan_value') not in (None, '') else (100.0 if unit == '%' else 10.0)
        except (ValueError, TypeError):
            pv = 100.0 if unit == '%' else 10.0
        try:
            wv = float(data['weight']) if data.get('weight') not in (None, '') else None
        except (ValueError, TypeError):
            wv = None

        raw_ids = data.get('assignee_ids')
        if not raw_ids:
            sid = data.get('assignee_id')
            raw_ids = sid if isinstance(sid, list) else ([x.strip() for x in str(sid).split(',') if x.strip()] if sid not in (None, '') else [])
        clean_ids = []
        for rid in raw_ids:
            try:
                uid = int(rid)
                if uid not in clean_ids:
                    clean_ids.append(uid)
            except (ValueError, TypeError):
                pass
        if not title:
            return jsonify({'status': 'error', 'message': 'Укажите название задачи'}), 400
        if not clean_ids:
            return jsonify({'status': 'error', 'message': 'Выберите хотя бы одного исполнителя'}), 400
        assignees = []
        for uid in clean_ids:
            u = db.session.get(User, uid)
            if not u:
                return jsonify({'status': 'error', 'message': f'Сотрудник ID {uid} не найден'}), 404
            if u.role_name == 'viewer':
                return jsonify({'status': 'error', 'message': f'Нельзя назначить задачу инвестору ({u.username})'}), 400
            assignees.append(u)
        dl_raw = data.get('deadline')
        dl_dt = parse_deadline(dl_raw)
        if dl_raw and not dl_dt:
            return jsonify({'status': 'error', 'message': 'Неверный формат дедлайна'}), 400

        nt = Task(title=title, description=desc, status='pending', complexity=comp, category=cat,
                  unit=unit, plan_value=pv, weight=wv, created_at=datetime.now(), deadline=dl_dt,
                  assignee_id=assignees[0].id, author_id=cu.id)
        db.session.add(nt)
        db.session.flush()
        for u in assignees:
            db.session.add(TaskAssignee(task_id=nt.id, user_id=u.id, status='pending', timeliness_coef=1.0, revision_count=0))
        db.session.commit()
        log_action(cu.id, cu.username, 'CRM', f'Назначена задача #{nt.id} ("{title[:35]}", x{comp}): {", ".join(u.username for u in assignees)}')
        return jsonify({'status': 'success', 'message': f'Задача назначена ({len(assignees)} чел.)!', 'task': nt.to_dict()})

    @app.route('/api/tasks/<int:task_id>/accept', methods=['POST'])
    def api_accept_task(task_id):
        if 'user_id' not in session:
            return jsonify({'status': 'error', 'message': 'Не авторизован'}), 401
        cu = db.session.get(User, session['user_id'])
        task = db.session.get(Task, task_id)
        if not task:
            return jsonify({'status': 'error', 'message': 'Задача не найдена'}), 404
        a = TaskAssignee.query.filter_by(task_id=task.id, user_id=cu.id).first()
        if not a:
            return jsonify({'status': 'error', 'message': 'Вы не исполнитель этой задачи'}), 403
        if a.status != 'pending':
            return jsonify({'status': 'error', 'message': 'Задача уже принята в работу'}), 400
        a.status = 'in_progress'
        a.accepted_at = datetime.now()
        task.sync_aggregate_state()
        db.session.commit()
        log_action(cu.id, cu.username, 'CRM', f'Принята задача #{task.id}')
        return jsonify({'status': 'success', 'message': 'Задача принята в работу!', 'task': task.to_dict(for_user_id=cu.id)})

    @app.route('/api/tasks/<int:task_id>/submit', methods=['POST'])
    def api_submit_task(task_id):
        if 'user_id' not in session:
            return jsonify({'status': 'error', 'message': 'Не авторизован'}), 401
        cu = db.session.get(User, session['user_id'])
        task = db.session.get(Task, task_id)
        if not task:
            return jsonify({'status': 'error', 'message': 'Задача не найдена'}), 404
        a = TaskAssignee.query.filter_by(task_id=task.id, user_id=cu.id).first()
        if not a:
            return jsonify({'status': 'error', 'message': 'Вы не исполнитель этой задачи'}), 403
        if a.status != 'in_progress':
            return jsonify({'status': 'error', 'message': 'Сдать можно только задачу в работе'}), 400

        if request.is_json:
            report_text = (request.get_json() or {}).get('employee_report', '').strip()
            uploaded = None
        else:
            report_text = request.form.get('employee_report', '').strip()
            uploaded = request.files.get('attachment')
        if not report_text:
            return jsonify({'status': 'error', 'message': 'Напишите краткий отчет перед сдачей'}), 400

        if uploaded and uploaded.filename:
            safe_name = make_safe_filename(uploaded.filename)
            uname = f"task_{task.id}_user_{cu.id}_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{safe_name}"
            full_path = os.path.join(TASKS_UPLOAD_FOLDER, uname)
            if a.attachment_path and os.path.exists(a.attachment_path):
                try:
                    os.remove(a.attachment_path)
                except OSError:
                    pass
            uploaded.save(full_path)
            a.attachment_path = full_path
            task.attachment_path = full_path

        a.employee_report = report_text
        a.status = 'review'
        a.submitted_at = datetime.now()
        task.employee_report = report_text
        task.sync_aggregate_state()
        db.session.commit()
        log_action(cu.id, cu.username, 'CRM', f'Отчет по задаче #{task.id} отправлен на проверку')
        return jsonify({'status': 'success', 'message': 'Отчет отправлен на проверку!', 'task': task.to_dict(for_user_id=cu.id)})

    @app.route('/api/tasks/<int:task_id>/review', methods=['POST'])
    def api_review_task(task_id):
        if 'user_id' not in session:
            return jsonify({'status': 'error', 'message': 'Не авторизован'}), 401
        cu = db.session.get(User, session['user_id'])
        if not cu or not cu.can_assign:
            return jsonify({'status': 'error', 'message': 'Только руководитель может проверять задачи'}), 403
        task = db.session.get(Task, task_id)
        if not task:
            return jsonify({'status': 'error', 'message': 'Задача не найдена'}), 404
        data = request.get_json() or {}
        action = data.get('action')
        comment = data.get('reviewer_comment', '').strip()
        t_uid = data.get('target_user_id') or data.get('assignee_id')

        if t_uid:
            ta = TaskAssignee.query.filter_by(task_id=task.id, user_id=int(t_uid)).first()
            if not ta:
                return jsonify({'status': 'error', 'message': 'Сотрудник не назначен на эту задачу'}), 404
            targets = [ta]
        else:
            in_rev = [a for a in task.assignments if a.status == 'review']
            targets = in_rev if in_rev else list(task.assignments)

        if action == 'approve':
            try:
                sc_int = int(data.get('score'))
                if not (1 <= sc_int <= 10):
                    raise ValueError
            except (TypeError, ValueError):
                return jsonify({'status': 'error', 'message': 'Оценка должна быть от 1 до 10'}), 400
            if data.get('complexity') not in (None, ''):
                try:
                    task.complexity = max(0.25, min(3.0, round(float(data['complexity']), 2)))
                except (ValueError, TypeError):
                    pass
            ef = None
            if data.get('fact_value') not in (None, ''):
                try:
                    ef = float(data['fact_value'])
                except (ValueError, TypeError):
                    pass
            now = datetime.now()
            last_c, last_f, last_r = 1.0, sc_int, ''
            for a in targets:
                if not a.accepted_at:
                    a.accepted_at = now
                if not a.submitted_at:
                    a.submitted_at = now
                c, _, reason = calc_timeliness_coef(task.deadline, a.submitted_at, a.revision_count or 0)
                fs = calculate_final_score(sc_int, c)
                a.score, a.timeliness_coef, a.final_score = sc_int, c, fs
                a.status, a.completed_at = 'completed', now
                if ef is not None:
                    a.fact_value = ef
                if comment:
                    a.reviewer_comment = comment
                last_c, last_f, last_r = c, fs, reason
            if comment:
                task.reviewer_comment = comment
            task.sync_aggregate_state()
            db.session.commit()
            for a in targets:
                recalc_user_avg(a.user_id)
            db.session.commit()
            log_action(cu.id, cu.username, 'CRM', f'Задача #{task.id} принята: {sc_int}×{last_c}={last_f} ({last_r})')
            return jsonify({
                'status': 'success',
                'message': f'Работа принята! {sc_int}/10 × коэф. {last_c} = {last_f}/10 ({last_r}).',
                'coef_details': {'timeliness_coef': last_c, 'final_score': last_f, 'reason': last_r},
                'task': task.to_dict()
            })

        if action == 'reject':
            if not comment:
                return jsonify({'status': 'error', 'message': 'Укажите комментарий, что нужно переделать!'}), 400
            if data.get('new_deadline'):
                ndt = parse_deadline(data['new_deadline'])
                if not ndt:
                    return jsonify({'status': 'error', 'message': 'Неверный формат дедлайна'}), 400
                task.deadline = ndt
            for a in targets:
                a.reviewer_comment = comment
                a.status, a.completed_at, a.score, a.final_score = 'in_progress', None, None, None
                a.revision_count = int(a.revision_count or 0) + 1
                if not a.accepted_at:
                    a.accepted_at = datetime.now()
            task.reviewer_comment = comment
            task.sync_aggregate_state()
            db.session.commit()
            for a in targets:
                recalc_user_avg(a.user_id)
            db.session.commit()
            log_action(cu.id, cu.username, 'CRM', f'Задача #{task.id} на доработку: {comment[:50]}')
            return jsonify({'status': 'success', 'message': 'Задача возвращена на доработку!', 'task': task.to_dict()})

        if action == 'extend_deadline':
            ndt = parse_deadline(data.get('new_deadline'))
            if not ndt:
                return jsonify({'status': 'error', 'message': 'Укажите корректную дату дедлайна'}), 400
            task.deadline = ndt
            if comment:
                task.reviewer_comment = comment
                for a in targets:
                    a.reviewer_comment = comment
            db.session.commit()
            log_action(cu.id, cu.username, 'CRM', f'Продлен срок задачи #{task.id}')
            return jsonify({'status': 'success', 'message': 'Дедлайн обновлен!', 'task': task.to_dict()})

        return jsonify({'status': 'error', 'message': 'Неизвестное действие'}), 400

    @app.route('/api/tasks/timeline', methods=['GET'])
    def api_get_timeline():
        if 'user_id' not in session:
            return jsonify({'status': 'error', 'message': 'Не авторизован'}), 401
        cu = db.session.get(User, session['user_id'])
        if not cu or cu.role_name == 'viewer':
            return jsonify({'status': 'error', 'message': 'Нет доступа к таймлайну'}), 403
        now = datetime.now()
        mb = max(0, min(6, request.args.get('months_before', type=int) or 0))
        ma = max(0, min(6, request.args.get('months_after', type=int) or 0))

        def _shift(y, m, d):
            tot = y * 12 + (m - 1) + d
            return tot // 12, (tot % 12) + 1

        try:
            sp, ep, mp = request.args.get('start_date'), request.args.get('end_date'), request.args.get('month')
            if sp and ep:
                p_start, p_end = datetime.strptime(sp, '%Y-%m-%d').date(), datetime.strptime(ep, '%Y-%m-%d').date()
            elif mp and re.match(r'^\d{4}-\d{2}$', mp):
                y, m = map(int, mp.split('-'))
                sy, sm = _shift(y, m, -mb)
                ey, em = _shift(y, m, ma)
                p_start, p_end = datetime(sy, sm, 1).date(), datetime(ey, em, calendar.monthrange(ey, em)[1]).date()
            else:
                sy, sm = _shift(now.year, now.month, -mb)
                ey, em = _shift(now.year, now.month, ma)
                p_start, p_end = datetime(sy, sm, 1).date(), datetime(ey, em, calendar.monthrange(ey, em)[1]).date()
        except ValueError:
            return jsonify({'status': 'error', 'message': 'Неверный формат дат'}), 400
        if p_end < p_start:
            p_start, p_end = p_end, p_start
        if (p_end - p_start).days > 366:
            p_end = p_start + timedelta(days=366)
        tot_days = (p_end - p_start).days + 1

        days_grid, months_hdr = [], []
        for i in range(tot_days):
            cd = p_start + timedelta(days=i)
            days_grid.append({'date': cd.strftime('%Y-%m-%d'), 'day': cd.day, 'month': cd.month, 'year': cd.year,
                              'weekday': cd.weekday(), 'is_weekend': cd.weekday() in (5, 6), 'is_today': cd == now.date()})
            if not months_hdr or months_hdr[-1]['month'] != cd.month or months_hdr[-1]['year'] != cd.year:
                months_hdr.append({'year': cd.year, 'month': cd.month, 'label': f"{MONTHS_RU.get(cd.month, '').capitalize()} {cd.year}", 'days_count': 1})
            else:
                months_hdr[-1]['days_count'] += 1

        users_list = [cu] if (request.args.get('only_me') == 'true' or not cu.can_assign) else (
            User.query.join(Role).filter(Role.name != 'viewer').order_by(User.full_name.asc().nulls_last(), User.username.asc()).all()
        )
        emps_out, all_lab_a, per_lab_a, over_tot = [], [], [], 0
        for emp in users_list:
            e_all_a = TaskAssignee.query.filter_by(user_id=emp.id).all()
            all_lab_a.extend(e_all_a)
            e_all_avg, _, _ = compute_weighted_average(e_all_a)
            e_tasks = Task.query.filter(Task.assignments.any(TaskAssignee.user_id == emp.id)).all()
            vis, e_per_a = [], []
            for t in e_tasks:
                pa = next((a for a in t.assignments if a.user_id == emp.id), None)
                ts = (t.created_at or now).date()
                te = t.deadline.date() if t.deadline else (pa.completed_at.date() if (pa and pa.completed_at) else (t.completed_at.date() if t.completed_at else max(ts, now.date())))
                if te < ts:
                    te = ts
                if te < p_start or ts > p_end:
                    continue
                if pa:
                    e_per_a.append(pa)
                    per_lab_a.append(pa)
                vs, ve = max(ts, p_start), min(te, p_end)
                s_idx, dur = (vs - p_start).days, (ve - vs).days + 1
                ti = t.to_dict(for_user_id=emp.id)
                ti.update({'real_start_date': ts.strftime('%Y-%m-%d'), 'real_end_date': te.strftime('%Y-%m-%d'),
                           'visible_start_date': vs.strftime('%Y-%m-%d'), 'visible_end_date': ve.strftime('%Y-%m-%d'),
                           'start_day_index': s_idx, 'grid_column_start': s_idx + 1, 'duration_days': dur,
                           'clipped_left': ts < p_start, 'clipped_right': te > p_end, '_ss': vs, '_se': ve})
                vis.append(ti)

            vis.sort(key=lambda x: (x['_ss'], -x['duration_days']))
            tracks, t_ends = [], []
            for it in vis:
                vs, ve = it.pop('_ss'), it.pop('_se')
                placed = None
                for idx, le in enumerate(t_ends):
                    if le < vs:
                        placed, t_ends[idx] = idx, ve
                        tracks[idx].append(it)
                        break
                if placed is None:
                    placed = len(tracks)
                    t_ends.append(ve)
                    tracks.append([it])
                it['track_index'] = placed

            e_per_avg, _, e_per_pts = compute_weighted_average(e_per_a)
            e_over = sum(1 for a in e_all_a if a.status != 'completed' and a.is_overdue)
            over_tot += e_over
            dn = emp.full_name or emp.username
            wds = [w for w in dn.split() if w]
            inits = (wds[0][0] + wds[1][0]).upper() if len(wds) >= 2 else dn[:2].upper()
            emps_out.append({
                'user_id': emp.id, 'username': emp.username, 'full_name': dn, 'initials': inits,
                'position': emp.position or DEFAULT_POSITION, 'department': emp.department or DEFAULT_DEPARTMENT,
                'base_allowance': float(emp.base_allowance if emp.base_allowance is not None else DEFAULT_BASE_ALLOWANCE),
                'role': emp.role_name, 'avg_score': e_all_avg, 'period_avg_score': e_per_avg,
                'period_weighted_points': e_per_pts, 'overdue_count': e_over,
                'completed_count': sum(1 for a in e_all_a if a.status == 'completed'),
                'tracks_count': max(1, len(tracks)), 'tracks': tracks, 'tasks_flat': vis
            })

        lab_all_avg, _, _ = compute_weighted_average(all_lab_a)
        lab_per_avg, _, lab_per_pts = compute_weighted_average(per_lab_a)
        return jsonify({
            'status': 'success',
            'period': {'start_date': p_start.strftime('%Y-%m-%d'), 'end_date': p_end.strftime('%Y-%m-%d'), 'total_days': tot_days},
            'months_header': months_hdr, 'days_grid': days_grid,
            'lab_stats': {
                'lab_avg_score': lab_all_avg, 'lab_period_avg_score': lab_per_avg, 'lab_period_weighted_points': lab_per_pts,
                'total_employees': len(emps_out), 'active_overdue_total': over_tot,
                'completed_in_period': sum(1 for a in per_lab_a if a.status == 'completed'), 'total_assignments_in_period': len(per_lab_a)
            },
            'employees': emps_out
        })

    @app.route('/api/analytics/user/<int:user_id>', methods=['GET'])
    def api_user_analytics(user_id):
        if 'user_id' not in session:
            return jsonify({'status': 'error', 'message': 'Не авторизован'}), 401
        cu = db.session.get(User, session['user_id'])
        if not cu or (not cu.can_assign and cu.id != user_id):
            return jsonify({'status': 'error', 'message': 'Нет доступа'}), 403
        tu = db.session.get(User, user_id)
        if not tu:
            return jsonify({'status': 'error', 'message': 'Пользователь не найден'}), 404
        try:
            ps, pe = _parse_period(request.args.get('month'), request.args.get('start_date'), request.args.get('end_date'))
        except ValueError:
            return jsonify({'status': 'error', 'message': 'Неверный формат дат'}), 400
        an = build_user_analytics(tu, TaskAssignee.query.filter_by(user_id=tu.id).all(), ps, pe)
        return jsonify({'status': 'success', 'period': {'start_date': ps.strftime('%Y-%m-%d') if ps else None, 'end_date': pe.strftime('%Y-%m-%d') if pe else None}, 'analytics': an})

    @app.route('/api/analytics/lab', methods=['GET'])
    def api_lab_analytics():
        if 'user_id' not in session:
            return jsonify({'status': 'error', 'message': 'Не авторизован'}), 401
        cu = db.session.get(User, session['user_id'])
        if not cu or not cu.can_assign:
            return jsonify({'status': 'error', 'message': 'Доступ только для руководства'}), 403
        try:
            ps, pe = _parse_period(request.args.get('month'), request.args.get('start_date'), request.args.get('end_date'))
        except ValueError:
            return jsonify({'status': 'error', 'message': 'Неверный формат дат'}), 400
        staff = User.query.join(Role).filter(Role.name != 'viewer').order_by(User.full_name.asc().nulls_last(), User.username.asc()).all()
        board, all_ta = [], []
        for emp in staff:
            tl = TaskAssignee.query.filter_by(user_id=emp.id).all()
            all_ta.extend(tl)
            an = build_user_analytics(emp, tl, ps, pe)
            board.append({k: an[k] for k in ('profile', 'scores', 'counts', 'rates', 'character')})
        board.sort(key=lambda x: (x['scores']['period_avg_score'], x['counts']['completed_total']), reverse=True)
        la, _, _ = compute_weighted_average(all_ta)
        psc = [r['scores']['period_avg_score'] for r in board if r['counts']['completed_total'] > 0]
        return jsonify({
            'status': 'success',
            'period': {'start_date': ps.strftime('%Y-%m-%d') if ps else None, 'end_date': pe.strftime('%Y-%m-%d') if pe else None},
            'lab_summary': {
                'lab_avg_score': la, 'lab_period_avg_score': round(sum(psc) / len(psc), 2) if psc else 0.0,
                'total_employees': len(board),
                'total_assigned': sum(r['counts']['total_assigned'] for r in board),
                'total_completed': sum(r['counts']['completed_total'] for r in board),
                'total_completed_late': sum(r['counts']['completed_late'] for r in board),
                'total_active_overdue': sum(r['counts']['active_overdue'] for r in board),
                'total_unsatisfactory': sum(r['counts']['unsatisfactory_count'] for r in board),
            },
            'employees': board
        })

    @app.route('/api/workcard/export/<int:user_id>', methods=['GET'])
    def api_export_workcard(user_id):
        if 'user_id' not in session:
            return jsonify({'status': 'error', 'message': 'Не авторизован'}), 401
        cu = db.session.get(User, session['user_id'])
        if not cu or (not cu.can_assign and cu.id != user_id):
            return jsonify({'status': 'error', 'message': 'Нет прав'}), 403
        tu = db.session.get(User, user_id)
        if not tu:
            return jsonify({'status': 'error', 'message': 'Пользователь не найден'}), 404
        now = datetime.now()
        mp = request.args.get('month')
        y, m = map(int, mp.split('-')) if (mp and re.match(r'^\d{4}-\d{2}$', mp)) else (now.year, now.month)
        ps, pe = datetime(y, m, 1).date(), datetime(y, m, calendar.monthrange(y, m)[1]).date()
        m_ta = [a for a in TaskAssignee.query.filter_by(user_id=tu.id).all() if a.task and any(
            d and ps <= d <= pe for d in (a.task.created_at.date() if a.task.created_at else None,
                                          a.task.deadline.date() if a.task.deadline else None,
                                          a.completed_at.date() if a.completed_at else None))]
        try:
            alw = float(request.args['base_allowance']) if request.args.get('base_allowance') not in (None, '') else None
        except (ValueError, TypeError):
            alw = None
        xlsx = generate_workcard_excel(
            tu, m_ta, y, m, base_allowance=alw,
            employer_name=request.args.get('employer_name', DEFAULT_EMPLOYER_NAME).strip() or DEFAULT_EMPLOYER_NAME,
            employer_position=request.args.get('employer_position', DEFAULT_EMPLOYER_POSITION).strip() or DEFAULT_EMPLOYER_POSITION,
            project_goal=request.args.get('goal', '').strip() or None,
            include_uncompleted=(request.args.get('only_completed', 'false').lower() != 'true')
        )
        surname = (tu.full_name or tu.username).strip().split()[0]
        fname = f"Раб_карта_{surname}_{MONTHS_RU.get(m, m)}_{y}.xlsx"
        log_action(cu.id, cu.username, 'CRM', f'Выгружена рабочая карта {tu.username} за {y}-{m:02d}')
        return send_file(xlsx, as_attachment=True, download_name=fname,
                         mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')

    @app.route('/api/workcard/export_all', methods=['GET'])
    def api_export_all_workcards():
        if 'user_id' not in session:
            return jsonify({'status': 'error', 'message': 'Не авторизован'}), 401
        cu = db.session.get(User, session['user_id'])
        if not cu or not cu.can_assign:
            return jsonify({'status': 'error', 'message': 'Доступ только для руководства'}), 403
        now = datetime.now()
        mp = request.args.get('month')
        y, m = map(int, mp.split('-')) if (mp and re.match(r'^\d{4}-\d{2}$', mp)) else (now.year, now.month)
        ps, pe = datetime(y, m, 1).date(), datetime(y, m, calendar.monthrange(y, m)[1]).date()
        en = request.args.get('employer_name', DEFAULT_EMPLOYER_NAME).strip() or DEFAULT_EMPLOYER_NAME
        ep = request.args.get('employer_position', DEFAULT_EMPLOYER_POSITION).strip() or DEFAULT_EMPLOYER_POSITION
        inc = (request.args.get('only_completed', 'false').lower() != 'true')
        staff = User.query.join(Role).filter(Role.name != 'viewer').order_by(User.full_name.asc().nulls_last(), User.username.asc()).all()
        zbuf = io.BytesIO()
        with zipfile.ZipFile(zbuf, 'w', zipfile.ZIP_DEFLATED) as zf:
            used = set()
            for emp in staff:
                m_ta = [a for a in TaskAssignee.query.filter_by(user_id=emp.id).all() if a.task and any(
                    d and ps <= d <= pe for d in (a.task.created_at.date() if a.task.created_at else None,
                                                  a.task.deadline.date() if a.task.deadline else None,
                                                  a.completed_at.date() if a.completed_at else None))]
                xlsx = generate_workcard_excel(emp, m_ta, y, m, employer_name=en, employer_position=ep, include_uncompleted=inc)
                sn = (emp.full_name or emp.username).strip().split()[0]
                fn = f"Раб_карта_{sn}_{MONTHS_RU.get(m, m)}_{y}.xlsx"
                if fn in used:
                    fn = f"Раб_карта_{sn}_{emp.username}_{MONTHS_RU.get(m, m)}_{y}.xlsx"
                used.add(fn)
                zf.writestr(fn, xlsx.getvalue())
        zbuf.seek(0)
        log_action(cu.id, cu.username, 'CRM', f'Выгружен ZIP рабочих карт ({len(staff)} чел.) за {y}-{m:02d}')
        return send_file(zbuf, as_attachment=True, download_name=f"Рабочие_карты_{MONTHS_RU.get(m, m)}_{y}.zip", mimetype='application/zip')

    @app.route('/api/tasks/<int:task_id>/delete', methods=['DELETE', 'POST'])
    def api_delete_task(task_id):
        if 'user_id' not in session:
            return jsonify({'status': 'error', 'message': 'Не авторизован'}), 401
        cu = db.session.get(User, session['user_id'])
        if not cu or not cu.can_assign:
            return jsonify({'status': 'error', 'message': 'Нет прав'}), 403
        task = db.session.get(Task, task_id)
        if not task:
            return jsonify({'status': 'error', 'message': 'Задача не найдена'}), 404
        uids = {a.user_id for a in task.assignments}
        for p in [a.attachment_path for a in task.assignments] + [task.attachment_path]:
            if p and os.path.exists(p):
                try:
                    os.remove(p)
                except OSError:
                    pass
        ttl = task.title
        db.session.delete(task)
        db.session.commit()
        for uid in uids:
            recalc_user_avg(uid)
        db.session.commit()
        log_action(cu.id, cu.username, 'CRM', f'Удалена задача #{task_id} ("{ttl[:40]}")')
        return jsonify({'status': 'success', 'message': 'Задача удалена'})

    @app.route('/api/tasks/<int:task_id>/attachment', methods=['GET'])
    def download_task_attachment(task_id):
        if 'user_id' not in session:
            return "Доступ запрещен", 403
        cu = db.session.get(User, session['user_id'])
        task = db.session.get(Task, task_id)
        if not task:
            return "Задача не найдена", 404
        if not any(a.user_id == cu.id for a in task.assignments) and not cu.can_assign:
            log_action(cu.id, cu.username, 'ВТОРЖЕНИЕ', f'Попытка скачать чужой отчет по задаче #{task.id}')
            return "Нет прав для скачивания", 403
        t_uid = request.args.get('user_id', type=int)
        if t_uid:
            ta = next((a for a in task.assignments if a.user_id == t_uid), None)
            fp = ta.attachment_path if ta else None
        else:
            my = next((a for a in task.assignments if a.user_id == cu.id and a.attachment_path), None)
            any_a = next((a for a in task.assignments if a.attachment_path), None)
            fp = my.attachment_path if my else (any_a.attachment_path if any_a else task.attachment_path)
        if not fp or not os.path.exists(fp):
            return "Файл не найден", 404
        return send_file(fp, as_attachment=True, download_name=repair_broken_download_name(os.path.basename(fp)))