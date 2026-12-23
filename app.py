"""Collect public Apple App Store reviews. Python 3.10+; no credentials."""
from __future__ import annotations

import csv
import json
import re
import time
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections import Counter
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Callable

META = dict(app_name='trackName', app_url='trackViewUrl', developer_name='artistName',
            developer_id='artistId', category='primaryGenreName', description='description',
            current_version='version', average_rating='averageUserRating',
            total_ratings='userRatingCount', price='price', currency='currency',
            release_date='releaseDate', last_updated='currentVersionReleaseDate')
FACTS = ['app_id', *META, 'storefront_country', 'review_id', 'review_title', 'review_text',
         'rating', 'review_date', 'review_updated_at', 'app_version', 'likes_count',
         'dislikes_count', 'developer_reply', 'reply_date', 'language', 'review_source',
         'review_url', 'selection_type', 'collected_at']
ANALYSIS = ['sentiment', 'sentiment_score', 'problem_category', 'user_problem', 'user_need',
            'feature_request', 'bug_detected', 'pricing_complaint', 'usability_complaint',
            'positive_aspects', 'negative_aspects', 'improvement_opportunity']
COLUMNS = FACTS + ANALYSIS
MAX_PAGES = 10
MIN_INTERVAL = 3.1  # Respect Apple's approximate 20 requests/minute search limit.


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def iso(value: Any) -> str:
    if not value:
        return ''
    try:
        d = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
        if d.tzinfo is None:
            return d.isoformat()
        return d.astimezone(timezone.utc).isoformat()
    except (ValueError, TypeError):
        return ''


class InputValidator:
    @staticmethod
    def parse(value: str) -> tuple[str, str | None]:
        value = str(value).strip()
        if not value:
            raise ValueError('Введите ссылку App Store или App ID.')
        if re.fullmatch(r'(?:id)?[1-9][0-9]{0,19}', value, re.I):
            return re.sub(r'^id', '', value, flags=re.I), None
        u = urllib.parse.urlsplit(value)
        if u.scheme != 'https' or u.netloc.lower() not in ('apps.apple.com', 'itunes.apple.com'):
            raise ValueError('Допустима только HTTPS-ссылка App Store или положительный числовой ID.')
        parts = [p for p in u.path.split('/') if p]
        if 'app' not in parts or not parts or not re.fullmatch(r'id[1-9][0-9]{0,19}', parts[-1]):
            raise ValueError('В ссылке не найден корректный App ID.')
        country = parts[0].lower() if re.fullmatch('[a-zA-Z]{2}', parts[0]) else None
        return parts[-1][2:], country

    @staticmethod
    def regions(value: str, fallback: str | None) -> list[str]:
        result = list(dict.fromkeys(re.split(r'[,;\s]+', value.strip().lower()))) if value.strip() else [fallback or 'us']
        if not all(re.fullmatch('[a-z]{2}', x) for x in result):
            raise ValueError('Регионы задаются двухбуквенными кодами через запятую: us,gb,de.')
        if len(result) > 20:
            raise ValueError('Не более 20 регионов за запуск.')
        return result

    @staticmethod
    def quotas(total: int, negative: int) -> None:
        if not 1 <= total <= 10000 or not 0 <= negative <= total:
            raise ValueError('Количество: 1–10000; отрицательных: от 0 до общего количества.')


class ErrorHandler:
    def __init__(self, emit: Callable[[str], None] = print):
        self.emit, self.errors, self.warnings = emit, [], []

    def warn(self, message: str) -> None:
        self.warnings.append(message)
        self.emit('ВНИМАНИЕ: ' + message)

    def error(self, message: str) -> None:
        self.errors.append(message)
        self.emit('ОШИБКА: ' + message)


class SourceError(Exception):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


class HTTPClient:
    def __init__(self, handler: ErrorHandler, interval: float = MIN_INTERVAL,
                 opener: Callable = urllib.request.urlopen, sleeper: Callable = time.sleep):
        self.handler, self.interval, self.opener, self.sleep = handler, interval, opener, sleeper
        self.last = None

    @staticmethod
    def retry_after(headers: Any) -> float:
        raw = headers.get('Retry-After') if headers else None
        try:
            return max(0, float(raw))
        except (TypeError, ValueError):
            try:
                return max(0, (parsedate_to_datetime(raw) - datetime.now(timezone.utc)).total_seconds())
            except (TypeError, ValueError, OverflowError):
                return 0

    def get(self, url: str) -> bytes:
        for attempt in range(4):
            if self.last is not None:
                self.sleep(max(0, self.interval - (time.monotonic() - self.last)))
            self.last = time.monotonic()
            try:
                req = urllib.request.Request(url, headers={'User-Agent': 'AppReviewResearch/1.0', 'Accept': '*/*'})
                with self.opener(req, timeout=20) as response:
                    return response.read()
            except urllib.error.HTTPError as e:
                info = f'HTTP {e.code}: {url}'
                transient = e.code in (408, 429) or 500 <= e.code < 600
                wait = self.retry_after(e.headers)
                status = e.code
                e.close()
            except (urllib.error.URLError, TimeoutError, OSError) as e:
                info, wait, status, transient = f'Сетевая ошибка: {e}', 0, None, True
            if not transient or attempt == 3:
                raise SourceError(info, status)
            if wait > 300:
                raise SourceError(info + '; сервер требует ожидания более 5 минут. Повторите позже.', status)
            delay = max(2 ** (attempt + 1), wait)
            self.handler.warn(f'{info}; повтор {attempt + 1}/3 через {delay:.1f} с.')
            self.sleep(delay)
        raise AssertionError('unreachable')


class AppMetadataFetcher:
    def __init__(self, http: HTTPClient):
        self.http = http

    def fetch(self, app_id: str, country: str) -> dict:
        url = 'https://itunes.apple.com/lookup?' + urllib.parse.urlencode(dict(id=app_id, country=country, entity='software'))
        try:
            data = json.loads(self.http.get(url))
            items = data['results']
            if not isinstance(items, list):
                raise TypeError('results is not a list')
        except (ValueError, KeyError, TypeError) as e:
            raise SourceError(f'{country}: некорректный JSON метаданных: {e}') from e
        item = next((x for x in items if isinstance(x, dict) and str(x.get('trackId')) == app_id and x.get('kind') == 'software'), None)
        if item is None:
            raise SourceError(f'{country}: приложение не найдено или недоступно в этом регионе.')
        result = {k: item.get(v) for k, v in META.items()}
        for k in ('release_date', 'last_updated'):
            result[k] = iso(result[k])
        return {'app_id': app_id, 'storefront_country': country, **result}


def label(entry: dict, key: str) -> str:
    obj = entry.get(key)
    return str(obj.get('label', '') or '') if isinstance(obj, dict) else ''


def integer(value: Any) -> int | None:
    try:
        n = int(value)
        return n if n >= 0 else None
    except (ValueError, TypeError):
        return None


class ReviewFetcher:
    def __init__(self, http: HTTPClient, handler: ErrorHandler):
        self.http, self.handler = http, handler

    @staticmethod
    def json_entries(raw: bytes) -> list[dict]:
        data = json.loads(raw)
        feed = data['feed']
        if not isinstance(feed, dict) or not any(k in feed for k in ('id', 'title', 'entry', 'link')):
            raise ValueError('Неизвестная структура feed')
        entries = feed.get('entry', [])
        if isinstance(entries, dict):
            entries = [entries]
        if not isinstance(entries, list) or not all(isinstance(e, dict) for e in entries):
            raise ValueError('Некорректный список entry')
        if entries and not any('im:rating' in e or 'im:name' in e or 'im:artist' in e for e in entries):
            raise ValueError('Неизвестная схема записей feed')
        return entries

    @staticmethod
    def xml_entries(raw: bytes) -> list[dict]:
        root = ET.fromstring(raw)
        if root.tag.split('}')[-1] != 'feed':
            raise ValueError('Ожидался Atom feed')
        entries = []
        for node in root.findall('{http://www.w3.org/2005/Atom}entry'):
            entry = {}
            for child in node:
                name = child.tag.split('}')[-1]
                if 'itunes.apple.com/rss' in child.tag:
                    name = 'im:' + name
                if name == 'link':
                    entry.setdefault('link', []).append({'attributes': child.attrib})
                else:
                    entry[name] = {'label': child.text or ''}
            entries.append(entry)
        return entries

    def page(self, app_id: str, country: str, page: int) -> tuple[list[dict], str]:
        base = f'https://itunes.apple.com/{country}/rss/customerreviews/page={page}/id={app_id}/sortby=mostrecent'
        try:
            return self.json_entries(self.http.get(base + '/json')), 'apple_rss_json'
        except (ValueError, KeyError, TypeError) as e:
            self.handler.warn(f'{country}/{page}: JSON не подходит ({e}); пробуем публичный Atom XML.')
        try:
            return self.xml_entries(self.http.get(base + '/xml')), 'apple_rss_xml'
        except (ValueError, ET.ParseError) as e:
            raise SourceError(f'{country}/{page}: не удалось разобрать XML: {e}') from e

    @staticmethod
    def negative_votes(entry: dict) -> int | None:
        helpful = integer(label(entry, 'im:voteSum'))
        total = integer(label(entry, 'im:voteCount'))
        return total - helpful if helpful is not None and total is not None and total >= helpful else None

    def fetch(self, metadata: dict, pages: int = MAX_PAGES, progress: Callable | None = None) -> list[dict]:
        app_id, country = metadata['app_id'], metadata['storefront_country']
        result, signatures = [], set()
        for page in range(1, pages + 1):
            self.handler.emit(f'{country}: страница {page}/{pages}')
            if progress:
                progress(page, pages)
            try:
                entries, source = self.page(app_id, country, page)
            except SourceError as e:
                self.handler.error(f'{country}, страница {page}: {e}. Повторите сбор позже.')
                break  # Do not bypass forbidden access, rate limits, or failed pages.
            reviews = []
            for entry in entries:
                if 'im:rating' not in entry:
                    continue  # App metadata header is not a review.
                rating, rid = integer(label(entry, 'im:rating')), label(entry, 'id').strip()
                if rating not in (1, 2, 3, 4, 5) or not rid:
                    self.handler.warn(f'{country}: пропущена запись с отсутствующим ID или неверной оценкой.')
                    continue
                links = entry.get('link', [])
                if isinstance(links, dict):
                    links = [links]
                review_url = ''
                if isinstance(links, list):
                    for link in links:
                        attrs = link.get('attributes', {}) if isinstance(link, dict) else {}
                        if isinstance(attrs, dict) and attrs.get('rel') == 'alternate' and isinstance(attrs.get('href'), str) and attrs['href'].startswith('https://'):
                            review_url = attrs['href']
                            break
                reviews.append({**metadata, 'review_id': rid,
                    'review_title': label(entry, 'title'), 'review_text': label(entry, 'content'),
                    'rating': rating, 'review_date': iso(label(entry, 'published')),
                    'review_updated_at': iso(label(entry, 'updated')), 'app_version': label(entry, 'im:version'),
                    'likes_count': integer(label(entry, 'im:voteSum')),
                    'dislikes_count': self.negative_votes(entry), 'developer_reply': '', 'reply_date': '',
                    'review_source': source, 'review_url': review_url, 'collected_at': utc_now()})
            if not reviews:
                break
            signature = tuple(r['review_id'] for r in reviews)
            if signature in signatures:
                self.handler.warn(f'{country}: источник повторил страницу; остановка пагинации.')
                break
            signatures.add(signature)
            result.extend(reviews)
        else:
            self.handler.warn(f'{country}: достигнут лимит {pages} страниц; более старые отзывы могут быть недоступны.')
        return result


class ReviewSelector:
    @staticmethod
    def select(rows: list[dict], total: int, negative: int) -> tuple[list[dict], dict]:
        def date(row: dict) -> str:
            return row.get('review_date') or row.get('review_updated_at') or ''
        ordered = sorted(rows, key=date, reverse=True)  # Stable order for undated entries.
        unique = {}
        for row in ordered:
            unique.setdefault(row['review_id'], row)
        pool = list(unique.values())
        fresh = pool[:total-negative]
        fresh_ids = {row['review_id'] for row in fresh}
        extra = [row for row in pool if row['rating'] <= 2 and row['review_id'] not in fresh_ids][:negative]
        output = [dict(row, selection_type='both' if row['rating'] <= 2 else 'fresh') for row in fresh]
        output.extend(dict(row, selection_type='negative') for row in extra)
        return output, {'fresh_selected': len(fresh), 'negative_additional': len(extra),
                        'negative_total': sum(r['rating'] <= 2 for r in output),
                        'duplicates_removed': len(rows)-len(pool)}


class LanguageDetector:
    def __init__(self, handler: ErrorHandler):
        self.handler = handler
        try:
            from langdetect import detect, DetectorFactory
            DetectorFactory.seed = 0
            self.detect = detect
        except ImportError:
            self.detect = None
            handler.warn('langdetect не установлен; язык останется пустым.')

    def language(self, value: str) -> str:
        if not self.detect or len(value.strip()) < 4:
            return ''
        try:
            return self.detect(value)
        except Exception:
            return ''  # Unknown, short, unsupported or mixed-language text.


class ReviewAnalyzer:
    """Conservative heuristics; empty means no sufficiently supported inference."""
    PATTERNS = {
        'bug_detected': r'\b(crash(?:es|ed|ing)?|bug[s]?|freeze[s]?|freezing|error[s]?)\b|вылета|завис|ошибк|баг',
        'pricing_complaint': r'\b(overpriced|too expensive|rip.?off)\b|дорого|завышенн|слишком дорог',
        'usability_complaint': r'\b(hard to use|confusing|unintuitive)\b|неудоб|непонятн',
    }

    def analyze(self, row: dict) -> dict:
        result = dict.fromkeys(ANALYSIS, '')
        rating = row['rating']
        result['sentiment'] = 'positive' if rating >= 4 else 'negative' if rating <= 2 else 'mixed_or_neutral'
        result['sentiment_score'] = (rating - 3) / 2  # Rating proxy, not NLP.
        text = f"{row.get('review_title', '')} {row.get('review_text', '')}"
        if row.get('language') not in ('en', 'ru'):
            return result
        categories, fragments = [], []
        for field, regex in self.PATTERNS.items():
            matched = re.search(regex, text, re.I)
            if matched:
                result[field] = True
                categories.append(field)
                fragments.append(matched.group())
        result['problem_category'] = '; '.join(categories)
        result['negative_aspects'] = '; '.join(fragments)
        # Extract verbatim evidence rather than inventing a need or recommendation.
        for sentence in re.split(r'(?<=[.!?])\s+|\n', text):
            sentence = sentence.strip()
            if not sentence:
                continue
            if not result['user_problem'] and any(re.search(p, sentence, re.I) for p in self.PATTERNS.values()):
                result['user_problem'] = sentence
            if not result['feature_request'] and re.search(r'\b(please add|wish you could|would like to have)\b|добавьте|хотелось бы', sentence, re.I):
                result['feature_request'] = sentence
                result['improvement_opportunity'] = 'Candidate for validation: ' + sentence
            if not result['user_need'] and re.search(r'\b(I need|I want|I wish)\b|мне нуж|мне хотел|хотелось бы', sentence, re.I):
                result['user_need'] = sentence
            if rating >= 4 and not result['positive_aspects'] and re.search(r'\b(love|great|excellent|easy to use)\b|отличн|удобно|нравится', sentence, re.I):
                result['positive_aspects'] = sentence
        return result


class DataProcessor:
    def __init__(self, handler: ErrorHandler):
        self.detector, self.analyzer = LanguageDetector(handler), ReviewAnalyzer()

    def process(self, rows: list[dict], analytics: bool) -> list[dict]:
        output = []
        for row in rows:
            row = dict(row)
            row['language'] = self.detector.language(f"{row.get('review_title', '')} {row.get('review_text', '')}")
            if analytics:
                row.update(self.analyzer.analyze(row))
            output.append({k: row.get(k, '') for k in COLUMNS})
        return output


class CSVExporter:
    @staticmethod
    def safe(value: Any) -> Any:
        # Excel formula-injection defense; genuine text is otherwise untouched.
        if isinstance(value, str) and (value.startswith(('\t', '\r', '\n')) or value.lstrip().startswith(('=', '+', '-', '@', '＝', '＋', '－', '＠'))):
            return "'" + value
        return value

    def export(self, rows: list[dict], app_id: str, directory: str | Path = '.') -> Path:
        folder = Path(directory)
        folder.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime('%Y-%m-%d_%H%M%S')
        path = folder / f'appstore_reviews_{app_id}_{stamp}.csv'
        if path.exists():
            raise FileExistsError(f'Файл уже существует: {path}')
        temp = path.with_suffix('.csv.tmp')
        expected = [{k: '' if r.get(k) is None else str(self.safe(r.get(k, ''))) for k in COLUMNS} for r in rows]
        try:
            with temp.open('w', encoding='utf-8-sig', newline='') as f:
                writer = csv.DictWriter(f, fieldnames=COLUMNS, quoting=csv.QUOTE_ALL)
                writer.writeheader()
                writer.writerows(expected)
            if not temp.read_bytes().startswith(b'\xef\xbb\xbf'):
                raise ValueError('Нет UTF-8 BOM')
            with temp.open(encoding='utf-8-sig', newline='') as f:
                reader = csv.DictReader(f, strict=True)
                actual = list(reader)
                if reader.fieldnames != COLUMNS or actual != expected:
                    raise ValueError('Проверка содержимого CSV не пройдена')
            ids = [r['review_id'] for r in actual]
            if any(not x for x in ids) or len(set(ids)) != len(ids):
                raise ValueError('Отсутствующие либо повторяющиеся review_id')
            temp.replace(path)
        except (OSError, UnicodeError, csv.Error, ValueError) as e:
            temp.unlink(missing_ok=True)
            raise RuntimeError(f'Ошибка записи или проверки CSV: {e}') from e
        return path.resolve()


def collect(value: str, regions: str = '', total: int = 50, negative: int = 25,
            analytics: bool = False, directory: str = '.', emit: Callable = print,
            progress: Callable | None = None, http: HTTPClient | None = None) -> tuple[list[dict], Path, dict]:
    started = time.monotonic()
    handler = ErrorHandler(emit)
    app_id, fallback = InputValidator.parse(value)
    countries = InputValidator.regions(regions, fallback)
    InputValidator.quotas(total, negative)
    http = http or HTTPClient(handler)
    metadata_fetcher = AppMetadataFetcher(http)
    verified = []
    for country in countries:
        emit(f'Проверка App ID {app_id}, регион {country}')
        try:
            verified.append(metadata_fetcher.fetch(app_id, country))
        except SourceError as e:
            handler.error(str(e))
    if not verified:
        raise SourceError('Приложение не удалось подтвердить ни в одном регионе. Проверьте ID, регион и сеть.')
    all_rows = []
    for i, metadata in enumerate(verified):
        emit(f"Приложение: {metadata['app_name']}")
        all_rows.extend(ReviewFetcher(http, handler).fetch(metadata, progress=(lambda p, n, i=i: progress(i*n+p, len(verified)*n)) if progress else None))
    if any(not (r.get('review_date') or r.get('review_updated_at')) for r in all_rows):
        handler.warn('Некоторые даты отсутствуют: такие записи помещены после датированных; строгая хронология невозможна.')
    selected, stats = ReviewSelector.select(all_rows, total, negative)
    if len(selected) < total:
        handler.warn(f'Получено {len(selected)} из {total}: недостаёт подходящих уникальных отзывов в доступных страницах; ошибки и ограничения указаны в журнале. Квоты не заменяются другими отзывами.')
    rows = DataProcessor(handler).process(selected, analytics)
    path = CSVExporter().export(rows, app_id, directory)
    dates = sorted(r['review_date'] or r['review_updated_at'] for r in rows if r['review_date'] or r['review_updated_at'])
    stats.update(app_name=verified[0]['app_name'], app_id=app_id, requested=total, collected=len(rows),
                 ratings=dict(Counter(r['rating'] for r in rows)), languages=dict(Counter(r['language'] or 'unknown' for r in rows)),
                 regions_requested=countries, regions_verified=[m['storefront_country'] for m in verified],
                 regions_in_csv=sorted({r['storefront_country'] for r in rows}), date_range=[dates[0], dates[-1]] if dates else [],
                 errors=len(handler.errors), warnings=len(handler.warnings), sources=sorted({r['review_source'] for r in rows}),
                 elapsed_seconds=round(time.monotonic()-started, 2), file=str(path))
    emit(json.dumps(stats, ensure_ascii=False, indent=2))
    if progress:
        progress(1, 1)
    return rows, path, stats



def streamlit_app() -> None:
    """Streamlit: submit only once, keep the result and CSV in the browser session."""
    import streamlit as st
    import pandas as pd

    st.set_page_config(page_title='App Store Reviews', page_icon='🔎', layout='wide')
    st.title('Исследование отзывов App Store')
    st.caption('Сбор отзывов конкурентов · поиск проблем пользователей · экспорт CSV')

    with st.sidebar:
        st.header('Параметры сбора')
        with st.form('collection_form', clear_on_submit=False):
            value = st.text_input('Ссылка App Store или App ID', placeholder='835599320')
            regions = st.text_input('Регионы магазина', placeholder='us, gb, de',
                help='Через запятую. Если пусто — регион ссылки или US. Это регион магазина, а не язык отзыва.')
            total = st.number_input('Всего отзывов', min_value=1, max_value=10000, value=50, step=1)
            negative = st.number_input('Дополнительные отрицательные', min_value=0, max_value=10000,
                value=25, step=1, help='Количество дополнительных уникальных отзывов на 1–2 звезды. Остальные — самые свежие любой оценки.')
            analytics = st.checkbox('Дополнительная аналитика', value=False,
                help='Тональность по оценке и простые RU/EN шаблоны; не полноценный ИИ-анализ.')
            submitted = st.form_submit_button('Начать сбор', type='primary', use_container_width=True)
        st.caption('Источник: публичные Apple iTunes Lookup и customerreviews RSS. До 10 страниц на регион.')

    if submitted:
        # Never replace data from a previous successful run until a new one has completed.
        try:
            app_id, fallback = InputValidator.parse(value)
            InputValidator.regions(regions, fallback)
            InputValidator.quotas(int(total), int(negative))
        except (ValueError, TypeError) as exc:
            st.error(str(exc))
        else:
            journal: list[str] = []
            progress_bar = st.progress(0, text='Проверка приложения…')
            with st.expander('Журнал выполнения', expanded=True):
                log_area = st.empty()
            def emit(message: str) -> None:
                journal.append(str(message))
                log_area.code('\n'.join(journal[-100:]), language=None)
            def progress(current: int, maximum: int) -> None:
                progress_bar.progress(min(1.0, max(0.0, current / max(1, maximum))),
                    text=f'Сбор страниц: {current} / {maximum}' if maximum > 1 else 'Сбор завершён')
            try:
                with tempfile.TemporaryDirectory(prefix='appstore_') as directory:
                    with st.spinner('Получение и обработка отзывов…'):
                        rows, path, stats = collect(value, regions, int(total), int(negative), analytics,
                            directory=directory, emit=emit, progress=progress)
                        csv_bytes = path.read_bytes()
                        filename = path.name
                stats['file'] = filename
                st.session_state['review_result'] = dict(rows=rows, csv_bytes=csv_bytes,
                    filename=filename, stats=stats, journal=journal, analytics=analytics)
                progress_bar.progress(100, text='Сбор завершён')
            except Exception as exc:
                progress_bar.empty()
                st.error(f'Сбор не завершён: {exc}')
                st.caption('Если ранее был выполнен успешный сбор, его результат остаётся доступен ниже.')

    result = st.session_state.get('review_result')
    if result is None:
        st.info('Введите ссылку или App ID в боковой панели и нажмите «Начать сбор».')
        st.markdown('**Примеры ввода:** `835599320`, `id835599320` или полная HTTPS-ссылка на приложение.')
        st.markdown('По умолчанию программа запрашивает 25 свежих отзывов любой оценки и ещё 25 уникальных отзывов с оценками 1–2 звезды. Для нескольких регионов выборка формируется из общего пула.')
        return

    rows, stats = result['rows'], result['stats']
    st.subheader(str(stats.get('app_name') or 'Результаты сбора'))
    st.caption(f"App ID: {stats['app_id']}  ·  Регионы: {', '.join(stats['regions_verified'])}  ·  Время: {stats['elapsed_seconds']} с")
    c1, c2, c3, c4 = st.columns(4)
    c1.metric('Собрано / запрошено', f"{stats['collected']} / {stats['requested']}")
    c2.metric('Отрицательные (1–2 ★)', stats['negative_total'])
    c3.metric('Удалено дубликатов', stats['duplicates_removed'])
    c4.metric('Ошибки источника', stats['errors'])
    if stats['collected'] < stats['requested'] or stats['errors']:
        st.warning('Выборка может быть неполной: доступные отзывы сохранены. Причины смотрите в журнале.')
    else:
        st.success('Запрошенное количество отзывов собрано и CSV проверен.')
    st.download_button('Скачать CSV', data=result['csv_bytes'], file_name=result['filename'],
        mime='text/csv', type='primary', key='download_reviews')

    if rows:
        frame = pd.DataFrame(rows, columns=COLUMNS)
        ratings = pd.Series(stats['ratings'], dtype='int64').reindex(range(1, 6), fill_value=0)
        languages = pd.Series(stats['languages'], dtype='int64').sort_values(ascending=False)
        left, right = st.columns(2)
        with left:
            st.markdown('**Оценки пользователей**')
            st.bar_chart(pd.DataFrame({'Отзывы': ratings}).rename_axis('Оценка'))
        with right:
            st.markdown('**Языки отзывов**')
            st.bar_chart(pd.DataFrame({'Отзывы': languages}).rename_axis('Язык'))

        st.subheader('Полученные отзывы')
        f1, f2, f3 = st.columns([1, 1, 2])
        rating_filter = f1.multiselect('Оценки', [1, 2, 3, 4, 5], default=[1, 2, 3, 4, 5])
        region_filter = f2.multiselect('Регионы', stats['regions_in_csv'], default=stats['regions_in_csv'])
        query = f3.text_input('Поиск по тексту и заголовку', placeholder='Например: подписка')
        shown = frame[frame['rating'].isin(rating_filter) & frame['storefront_country'].isin(region_filter)]
        if query.strip():
            mask = shown['review_title'].fillna('').str.contains(query.strip(), case=False, regex=False) | shown['review_text'].fillna('').str.contains(query.strip(), case=False, regex=False)
            shown = shown[mask]
        st.caption(f'Показано {len(shown)} из {len(frame)}. Скачивание сохраняет всю исходную выборку.')
        preview_columns = ['rating', 'review_title', 'review_text', 'review_updated_at', 'storefront_country', 'language', 'selection_type', 'app_version']
        if result['analytics']:
            preview_columns += ['sentiment', 'problem_category', 'feature_request']
        st.dataframe(shown[preview_columns], hide_index=True, use_container_width=True, height=440)
        with st.expander('Все 42 столбца'):
            st.dataframe(shown, hide_index=True, use_container_width=True)
    else:
        st.info('Источник не вернул подходящих отзывов. CSV содержит заголовки столбцов.')

    with st.expander('Статистика и журнал последнего сбора'):
        st.json({k:v for k,v in stats.items() if k != 'file'})
        st.code('\n'.join(result['journal']), language=None)
    with st.expander('Как интерпретировать данные'):
        st.write('Свежие отзывы с оценкой 1–2 получают метку both, дополнительные отрицательные — negative, остальные свежие — fresh. Изменённые и опубликованные даты разделены. Если источник не сообщает поле, оно пустое. Аналитика, при включении, основана на рейтинге и простых правилах и не является фактическим содержанием отзыва.')


if __name__ == '__main__':
    streamlit_app()
