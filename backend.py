#!/usr/bin/env python

__license__   = 'GPL v3'
__copyright__ = '2025, un_pogaz <un.pogaz@gmail.com>'


try:
    load_translations()
except NameError:
    pass  # load_translations() added in calibre 1.9

import csv
import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from enum import Enum, auto
from functools import lru_cache, partial
from typing import Callable, Dict, List, NamedTuple, Set, Tuple, Union

from calibre.db.cache import Cache
from calibre.db.fields import IdentifiersField, ManyToManyField, ManyToOneField, OneToOneField, SeriesField
from calibre.utils.date import is_date_undefined
from calibre.utils.icu import lower as icu_lower

from .common_utils import CALIBRE_VERSION, current_db
from .common_utils.librarys import get_BookIds_search, get_BookIds_selected, get_BookIds_virtual

DataCell = Union[str, int, float, bool, datetime, Tuple[str, ...], Dict[str, Union[str, None]], None]

NULL = 'NULL'


class CSV(csv.Dialect):
    delimiter = ','
    quotechar = '"'
    doublequote = True
    lineterminator = '\n'
    quoting = csv.QUOTE_ALL


CSV_CODE = '''\
class CSV(csv.Dialect):
    delimiter = ','
    quotechar = '"'
    doublequote = True
    lineterminator = '\\n'
    quoting = csv.QUOTE_ALL
'''


class MatchType(Enum):
    insensitive_equal = auto()
    strict_equal = auto()
    search = auto()
    
    @staticmethod
    def _data() -> Dict['MatchType', Tuple[str, str]]:
        return {
            MatchType.insensitive_equal: (
                _('Case insensitive equal'),
                _('Will match the seeked value, regardeless of the case. Calibre default behavior.'),
            ),
            MatchType.strict_equal: (
                _('Case sensitive equal'),
                _('Strictly match the seeked value, with taking account of the case.'),
            ),
            MatchType.search: (
                _('Calibre search'),
                _('Use the <a href="{}">Calibre search engine</a>. No book field to match is required for this mode.')
                .format('https://manual.calibre-ebook.com/gui.html#the-search-interface'),
            ),
        }
    
    @property
    def label(self) -> str:
        return self._data()[self][0]
    
    @property
    def description(self) -> str:
        return self._data()[self][1]
    
    @staticmethod
    def no_book_field() -> Set['MatchType']:
        return {MatchType.search,}


class TagsMatch(Enum):
    equal = auto()
    contain = auto()
    subset = auto()
    
    @staticmethod
    def _data() -> Dict['TagsMatch', Tuple[str, str]]:
        return {
            TagsMatch.equal: (
                _('Equal'),
                _('Only match books that have the <i>exact</i> same collection of values.'),
            ),
            TagsMatch.contain: (
                _('Contain'),
                _('Match any book that are equal or contain the seeked values, regardeless if the book have more values.<br>'
                'For example, the CSV value "green, blue" will macth any book with the same value, but also "green, blue, red".'),
            ),
            TagsMatch.subset: (
                _('Subset'),
                _('Match any book that are equal or a subset of the seeked values. Presence of any foreign value will '
                'invalid the match.<br>For example, the CSV value "green, blue, red" will macth any book with the '
                'same value, but also "green, blue", but not "green, blue, black".'),
            ),
        }
    
    @property
    def label(self) -> str:
        return self._data()[self][0]
    
    @property
    def description(self) -> str:
        return TagsMatch._data()[self][1]


class UpdateScope(Enum):
    library = auto()
    virtual = auto()
    search = auto()
    select = auto()
    
    @staticmethod
    def _data() -> Dict['UpdateScope', str]:
        return {
            UpdateScope.library: _('No restrain'),
            UpdateScope.virtual: _('Virtual library'),
            UpdateScope.search: _('Current search'),
            UpdateScope.select: _('Selection'),
        }
    
    @property
    def label(self) -> str:
        return self._data()[self]


class OptionsUpdate(NamedTuple):
    class Item(NamedTuple):
        label: str
        description: str
    
    series_with_index: bool = False
    append_tags_value: bool = False
    dont_change_case: bool = False
    
    match_type: MatchType = MatchType.insensitive_equal
    tags_match: TagsMatch = TagsMatch.equal
    update_scope: UpdateScope = UpdateScope.library
    
    ignore_errors: bool = False
    
    @staticmethod
    def _data() -> Dict[str, Item]:
        return {
            'series_with_index': OptionsUpdate.Item(
                _('Series-type fields include index'),
                _('The value contain both the series name and the series index with the Calibre format "{}".')
                .format(_('&lt;Series name&gt; [&lt;Index&gt;]')),
            ),
            'append_tags_value': OptionsUpdate.Item(
                _('Append value for tags-type fields'),
                _('By default, the plugin completely replace the values of the tags-type fields by the one provide in the CSV. '
                'This option allow to merge the CSV value to the one inside the library.'),
            ),
            'dont_change_case': OptionsUpdate.Item(
                _('Do not change the case if existing'),
                _('When updating a value that it similar to a value already existing in the library, '
                'if the values are textualy the same but only the case is different, by default '
                'the plugin will replace the case of the library value by the one in the CSV. '
                'This option have to purpose to preserve the case of the libray version '
                'of the value instead to use the CSV one.'),
            ),
            'ignore_errors': OptionsUpdate.Item(
                _('Ignore errors'),
                _('Update and ignore any errors (the field will be not updated).<br>'
                'Note that errors are still show in the preview for informational purposes.'),
            ),
        }
    
    @staticmethod
    def items() -> List[Tuple[str, Item]]:
        yield from OptionsUpdate._data().items()
    
    @staticmethod
    def values() -> List[Item]:
        yield from OptionsUpdate._data().values()


@dataclass
class CSVdataError:
    column: int
    line: int
    header: str
    field: str
    exc: Exception
    
    @property
    def exc_text(self):
        return f'{self.exc.__class__.__name__}: {self.exc}'


class CSVdata(NamedTuple):
    headers: List[str]
    rows: List[List[DataCell]]
    errors: List[CSVdataError] = None


class UpdateDataRow(NamedTuple):
    seek: DataCell
    data: Dict[str, DataCell]
    book_ids: Set[int]


def get_all_fields() -> Set[str]:
    from calibre.library.catalogs import FIELDS
    db = current_db()
    fm = db.field_metadata
    rslt = set(FIELDS)
    rslt.difference_update(('all', 'ondevice', 'formats', 'cover'))
    for field in fm.custom_field_keys():
        rslt.add(field)
        if fm[field]['datatype'] == 'series':
            rslt.add(field + '_index')
    if CALIBRE_VERSION >= (9,00,0):
        rslt.add('pages')
    return rslt


def get_seekable_fields() -> Set[str]:
    db = current_db()
    fm = db.field_metadata
    rslt = get_all_fields()
    exclude = {'library_name', 'comments'}
    for field in rslt:
        if field not in fm:
            continue
        if fm[field]['datatype'] == 'composite':
            exclude.add(field)
        if fm[field]['datatype'] == 'datetime':
            exclude.add(field)
        if fm[field]['datatype'] == 'comments' and fm[field]['display'].get('interpret_as') != 'short-text':
            exclude.add(field)
    return rslt.difference(exclude)


def get_writable_fields() -> Set[str]:
    db = current_db()
    fm = db.field_metadata
    rslt = get_all_fields()
    exclude = {'library_name', 'id', 'uuid', 'size', 'pages'}
    for field in rslt:
        if field not in fm:
            continue
    return rslt.difference(exclude)


def get_special_fields() -> Tuple[Set[str], Set[str], Set[str]]:
    db = current_db().new_api
    series_field = set()
    tags_field = set()
    identifiers_field = set()
    for k,v in db.fields.items():
        if isinstance(v, SeriesField):
            series_field.add(k)
        if isinstance(v, ManyToManyField):
            tags_field.add(k)
        if isinstance(v, IdentifiersField):
            identifiers_field.add(k)
    return series_field, tags_field.difference(identifiers_field), identifiers_field


def field_name(field: str, field_metadata: Dict) -> str:
    from .common_utils.librarys import field_name
    if isinstance(field, MatchType):
        return field.label
    return field_name(field, field_metadata)


def parse_isbn(x):
    from calibre.db.write import single_text
    from calibre.ebooks.metadata import check_isbn
    
    x = single_text(x)
    if not x:
        return None
    
    rslt = check_isbn(x)
    if not rslt:
        return x
    return rslt


def adapt_uuid(x):
    from uuid import UUID
    
    from calibre.db.write import single_text
    
    x = single_text(x)
    if not x:
        return None
    
    try:
        return str(UUID(hex=x, version=4))
    except Exception:
        raise ValueError(f'badly formed hexadecimal UUID string: {x!r}')


series_index_pat = re.compile(r'(.+)\s+\[([0-9]+(\.[0-9]+)?)\]')


def adapt_series_index(x):
    from calibre.db.write import adapt_series_index
    
    return max(0.0, adapt_series_index(x))


def split_series_with_index(x):
    from calibre.db.write import single_text
    
    x = single_text(x)
    if not x:
        return None
    
    m = series_index_pat.fullmatch(x)
    if not m:
        raise ValueError(f'invalid value for series with index: {x!r}')
    return m.group(1), adapt_series_index(m.group(2))


def adapt_series_with_index(x):
    x = split_series_with_index(x)
    if not x:
        return None
    return f'{x[0]} [{x[1]}]'


def adapt_enumeration(values, x):
    from calibre.db.write import single_text
    
    x = single_text(x)
    if not x:
        return None
    
    if x not in values:
        raise ValueError(f'value is not part of allowed enumeration: {x!r}')
    return x


def adapt_authors(x):
    from calibre.db.write import multiple_text
    m = {'cache_to_list': ',', 'ui_to_list': '&', 'list_to_ui': ' & '}
    rslt = multiple_text(m['ui_to_list'], m['list_to_ui'], x)
    return tuple(y.replace('|', ',') for y in rslt)


@lru_cache(maxsize=2)
def unknown_author():
    from calibre.db.write import get_adapter
    metadata = {'datatype':'text', 'is_multiple': {'cache_to_list': ',', 'ui_to_list': '&', 'list_to_ui': ' & '}}
    return get_adapter('authors', metadata)(None)


def get_adapter(name: str, field_metadata: Dict, *, series_with_index=False) -> Callable[[str], DataCell]:
    from calibre.db.write import get_adapter
    
    if name == MatchType.search:
        def ans(x):
            if not x:
                return None
            x = x.strip()
            if not x:
                return None
            return x
        return ans
    
    metadata = defaultdict(dict)
    if name == 'isbn':
        adapter =  parse_isbn
    elif name == 'uuid':
        adapter =  adapt_uuid
    elif name == 'authors':
        adapter =  adapt_authors
    else:
        metadata = field_metadata[name]
        metadata_alt = field_metadata.get(name[:-len('_index')], {})
        if metadata['datatype'] == 'series' and series_with_index:
            adapter = adapt_series_with_index
        elif metadata_alt.get('datatype') == 'series':
            adapter = adapt_series_index
        elif metadata['datatype'] == 'enumeration':
            adapter = partial(adapt_enumeration, set(metadata['display']['enum_values']))
        else:
            adapter = get_adapter(name, metadata)
    
    def ans(x):
        if x == '':
            return ''
        elif x == NULL:
            return None
        
        rslt = adapter(x)
        if metadata['datatype'] == 'rating' and rslt == 0:
            return None
        if isinstance(rslt, (list, tuple, set, dict)) and not rslt:
            return None
        if isinstance(rslt, datetime) and is_date_undefined(rslt):
            return None
        if name == 'author_sort' and not rslt:
            return None
        if isinstance(rslt, (list, tuple, set)):
            return tuple(rslt)
        if isinstance(rslt, dict):
            for k,v in rslt.items():
                if v == NULL or not v:
                    rslt[k] = None
        return rslt
    return ans


def load_csv_file(csv_path: str, validate: bool=True, sanitize: bool=True) -> CSVdata:
    '''
    Load a CSV file from the given path.
    
    validate: perform additional check of the content (2 columns, 2 rows, no empty header)
    sanitize:
        1) ensure that the content is a "rectangle table" (every row as the header length)
        2) skip empty blank lines (0 value)
        3) strip headers and values
    '''
    with open(csv_path, encoding='utf-8') as f:
        raw = f.read()
    
    raw = raw.lstrip('\ufeff')  # UTF-8 BOM
    raw = '\n'.join(raw.splitlines())  # uniform newlines
    # make lines list IMPORTANT! keep newlines end
    raw = list(csv.reader(raw.splitlines(True), CSV))
    if not raw:
        raise ValueError(_('The input CSV is empty.'))
    
    header = raw[0]
    data = raw[1:]
    
    if validate:
        if not data:
            raise ValueError(_('The input CSV need at least 2 rows (one for the header and the others for the data).'))
        if len(header) < 2:
            raise ValueError(_('The input CSV need at least 2 columns (one has reference and the others for the data).'))
    
    if sanitize:
        header = [' '.join(h.strip().splitlines()) for h in header]
        data = [d for d in data if d]
        h = len(header)
        for i,row in enumerate(data):
            if len(row) < h:
                row.extend('' for x in range(h-len(row)))
            data[i] = [e.strip() for e in row[:h]]
    
    return CSVdata(header, data)


def export_csv_file(
    csv_path: str,
    fields: Dict[str, str],
    ids: List[int],
    *,
    series_with_index: bool=False,
    replace_newline_space: bool=False,
) -> None:
    db = current_db().new_api
    nlc = ' ' if replace_newline_space else '\n'
    with open(csv_path, 'w', encoding='utf-8', newline='\n') as f:
        f.write('\ufeff')  # UTF-8 BOM
        writer = csv.writer(f, CSV)
        writer.writerow(fields.values())
        for id in ids:
            row = []
            mi = db.get_metadata(id)
            for field in fields.keys():
                value = mi.format_field(field, series_with_index=series_with_index)[1] or ''
                value = nlc.join(value.strip().splitlines())
                row.append(value)
            writer.writerow(row)


def parse_update_data(csv_data: CSVdata, fields_map: List[Tuple[str, int]], options: OptionsUpdate) -> CSVdata:
    x, tags_field, identifiers_field = get_special_fields()
    fm = current_db().field_metadata
    data = []
    errors = []
    adapters = {f:get_adapter(f, fm, series_with_index=options.series_with_index) for f,c in fields_map}
    for r,row in enumerate(csv_data.rows):
        tbl = []
        for f,c in fields_map:
            try:
                tbl.append(adapters[f](row[c]))
            except Exception as err:
                tbl.append(CSVdataError(
                    c+1, r+1,
                    csv_data.headers[c],
                    field_name(f, fm),
                    err,
                ))
        
        for i,v in enumerate(tbl):
            if v:
                continue
            f, c = fields_map[i]
            if f in identifiers_field:
                v = ''
            if f in tags_field and options.append_tags_value:
                v = ''
            tbl[i] = v
        
        if isinstance(tbl[0], (int, float, bool)) or tbl[0]:
            data.append(tbl)
            errors.extend(e for e in tbl if isinstance(e, CSVdataError))
    
    return CSVdata(
        [f for f,c in fields_map],
        data,
        errors=errors,
    )


def parse_preview_data(data: CSVdata) -> CSVdata:
    fm = current_db().field_metadata
    pre_header = [field_name(h, fm) for h in data.headers]
    pre_data = []
    
    def map_dict(kv):
        k,v = kv
        if not v:
            v = NULL
        return f'{k}:{v}'
    
    for row in data.rows:
        tbl = []
        pre_data.append(tbl)
        for value in row:
            if value is None:
                value = NULL
            elif isinstance(value, (int, float, bool)):
                value = str(value).lower()
            elif isinstance(value, datetime):
                value = value.isoformat(' ')
                value = value.replace('+00:00', '')
                value = value.replace('00:00:00', '')
            elif isinstance(value, (list, tuple)):
                sv = fm.get('is_multiple', {}).get('list_to_ui', ', ')
                value = sv.join(value)
            elif isinstance(value, dict):
                sv = fm.get('is_multiple', {}).get('list_to_ui', ', ')
                value = sv.join(map(map_dict, value.items()))
            if isinstance(value, str):
                value = value.strip()
            tbl.append(value)
    
    return data._replace(headers=pre_header, rows=pre_data)


def case_sensitive_key(case_sensitive: bool) -> Callable[[DataCell], Union[bytes, DataCell]]:
    if case_sensitive:
        return lambda x:x
    def f(x):
        if isinstance(x, str):
            return icu_lower(x)
        return x
    return f


def _book_ids_identifiers(db: Cache, field: str, rows: List[UpdateDataRow], case_sensitive: bool):
    field_table = db.fields[field]
    if not isinstance(field_table, IdentifiersField):
        raise TypeError(f'Target field to seek is not a {IdentifiersField.__name__!r}')
    
    key = case_sensitive_key(case_sensitive)
    rslt = []
    for r in rows:
        r.book_ids.clear()
        if not r.seek:
            continue
        
        # map for this identifiers list
        rslt_map = defaultdict(dict)
        for k,v in r.seek.items():
            rslt_map[k][key(v)] = []
            book_ids = field_table.table.col_book_map[k]
            for i in book_ids:
                vv = field_table.table.book_col_map[i][k]
                kk = key(vv)
                if kk in rslt_map[k]:
                    rslt_map[k][kk].append(i)
        
        # filter intersection
        book_ids = set()
        for v in rslt_map.values():
            for vv in v.values():
                book_ids.update(vv)
        for v in rslt_map.values():
            for vv in v.values():
                if vv:
                    book_ids.intersection_update(vv)
        
        r.book_ids.update(book_ids)


def _book_ids_series(db: Cache, field: str, rows: List[UpdateDataRow], case_sensitive: bool, series_with_index: bool):
    indexs = []
    values = rows
    if series_with_index:
        values = []
        indexs = []
        for r in rows:
            sn, si = split_series_with_index(r.seek)
            values.append(UpdateDataRow(seek=sn, data={}, book_ids=set()))
            indexs.append(si)
    
    _book_ids_many_one(db, field, values, case_sensitive=case_sensitive)
    if not series_with_index:
        return
    
    for i,v,r in zip(indexs, values, rows):
        r.book_ids.clear()
        def f(x):
            return db.field_for(f'{field}_index', x) == i
        r.book_ids.update(filter(f, v.book_ids))


def _book_ids_one_one(db: Cache, field: str, rows: List[UpdateDataRow], case_sensitive: bool) -> List[List[int]]:
    field_table = db.fields[field]
    if not isinstance(field_table, OneToOneField):
        raise TypeError(f'Target field {field!r} is not a {OneToOneField.__name__!r}')
    
    key = case_sensitive_key(case_sensitive)
    # registre the values
    value_map = {}
    for r in rows:
        value_map[key(r.seek)] = []
    
    if field == 'series_index':
        bcm = db.fields['series'].table.book_col_map
        def f(kv):
            return kv[0] in bcm and key(kv[1]) in value_map
    else:
        def f(kv):
            return key(kv[1]) in value_map
    
    for k,v in filter(f, field_table.table.book_col_map.items()):
        value_map[key(v)].append(k)
    
    for r in rows:
        r.book_ids.clear()
        r.book_ids.update(value_map[key(r.seek)])


def _book_ids_many_one(db: Cache, field: str, rows: List[UpdateDataRow], case_sensitive: bool) -> List[List[int]]:
    field_table = db.fields[field]
    if not isinstance(field_table, ManyToOneField):
        raise TypeError(f'Target field {field!r} is not a {ManyToOneField.__name__!r}')
    
    key = case_sensitive_key(case_sensitive)
    rmap = {key(v): k for k, v in field_table.table.id_map.items()}
    item_map = {r.seek: rmap.get(key(r.seek), None) for r in rows}
    
    for r in rows:
        r.book_ids.clear()
        book_ids = field_table.table.col_book_map.get(item_map[r.seek], set())
        r.book_ids.update(book_ids)


def _book_ids_many_many(db: Cache, field: str, rows: List[UpdateDataRow], case_sensitive: bool, tags_match: TagsMatch):
    field_table = db.fields[field]
    if not isinstance(field_table, ManyToManyField):
        raise TypeError(f'Target field {field!r} is not a {ManyToManyField.__name__!r}')
    
    flat_values = set()
    for r in rows:
        flat_values.update(r.seek)
    
    key = case_sensitive_key(case_sensitive)
    key_map = {key(v): k for k, v in field_table.table.id_map.items()}
    item_map = {v: key_map.get(key(v), None) for v in flat_values}
    
    cbm = field_table.table.col_book_map
    bcm = field_table.table.book_col_map
    for r in rows:
        r.book_ids.clear()
        if not r.seek:
            continue
        
        book_ids = set()
        tags_set = set()
        for t in r.seek:
            book_ids.update(cbm.get(item_map[t]) or set())
            tags_set.add(item_map[t])
        
        def f(book_id):
            book_set = set(bcm[book_id])
            if tags_set == book_set:
                return True
            if tags_match == TagsMatch.contain:
                return tags_set.issubset(book_set)
            if tags_match == TagsMatch.subset:
                intr = bool(tags_set.intersection(book_set))
                diff = bool(book_set.difference(tags_set))
                return intr and not diff
            return False
        
        r.book_ids.update(filter(f, book_ids))


def _book_ids_search(db: Cache, rows: List[UpdateDataRow]):
    for r in rows:
        r.book_ids.clear()
        if not r.seek:
            continue
        r.book_ids.update(db.search(r.seek))


def process_book_ids(field: str, rows: List[UpdateDataRow], options: OptionsUpdate):
    db = current_db().new_api
    
    if field == MatchType.search:
        _book_ids_search(db, rows)
        return
    
    case_sensitive = options.match_type == MatchType.strict_equal
    
    if field == 'id':
        for r in rows:
            if db.has_id(r.seek):
                r.book_ids.add(r.seek)
        return
    if field == 'uuid':
        for r in rows:
            id = db.lookup_by_uuid(r.seek)
            if id:
                r.book_ids.add(id)
        return
    if field == 'isbn':
        tbl = [r._replace(seek={'isbn': r.seek}) for r in rows]
        _book_ids_identifiers(db, 'identifiers', tbl, case_sensitive=case_sensitive)
        return
    
    field_table = db.fields[field]
    if isinstance(field_table, IdentifiersField):
        _book_ids_identifiers(db, field, rows, case_sensitive=case_sensitive)
        return
    if isinstance(field_table, SeriesField):
        _book_ids_series(db, field, rows, case_sensitive=case_sensitive, series_with_index=options.series_with_index)
        return
    
    fm = db.field_metadata[field]
    dt = fm['datatype']
    
    if dt in {'int', 'float', 'bool'}:
        _book_ids_one_one(db, field, rows, case_sensitive=None)
        return
    
    if dt in {'rating'}:
        _book_ids_many_one(db, field, rows, case_sensitive=None)
        return
    if dt in {'enumeration'}:
        _book_ids_many_one(db, field, rows, case_sensitive=case_sensitive)
        return
    
    if dt == 'text':
        if isinstance(field_table, ManyToOneField):
            _book_ids_many_one(db, field, rows, case_sensitive=case_sensitive)
            return
        if isinstance(field_table, OneToOneField):
            _book_ids_one_one(db, field, rows, case_sensitive=case_sensitive)
            return
        if isinstance(field_table, ManyToManyField):
            _book_ids_many_many(db, field, rows, case_sensitive=case_sensitive, tags_match=options.tags_match)
            return
    
    raise NotImplementedError(_('The type of the field {!r} is not supported.').format(field))


def restrain_book_ids(rows: List[UpdateDataRow], update_scope: UpdateScope):
    if update_scope == UpdateScope.library:
        return
    
    scope_book_ids = set()
    if update_scope == UpdateScope.virtual:
        scope_book_ids = set(get_BookIds_virtual(False))
    if update_scope == UpdateScope.search:
        scope_book_ids = set(get_BookIds_search(False))
    if update_scope == UpdateScope.select:
        scope_book_ids = set(get_BookIds_selected(False))
    
    for r in rows:
        r.book_ids.intersection_update(scope_book_ids)


def build_update_row(data: CSVdata, options: OptionsUpdate) -> List[UpdateDataRow]:
    if not data or not data.headers or not data.rows or len(data.headers) < 2:
        return []
    
    def f(headers, data_row):
        data = {}
        for i, cell in enumerate(data_row):
            if i == 0:
                continue
            if isinstance(cell, CSVdataError):
                continue
            if cell == '':
                continue
            data[headers[i]] = cell
        return UpdateDataRow(
            seek=data_row[0],
            data=data,
            book_ids=set(),
        )
    
    update_data = [f(data.headers, r) for r in data.rows if not isinstance(r[0], CSVdataError)]
    process_book_ids(data.headers[0], update_data, options)
    restrain_book_ids(update_data, options.update_scope)
    return update_data


def build_update_map(data: List[UpdateDataRow], options: OptionsUpdate) -> Dict[str, Dict[str, DataCell]]:
    db = current_db().new_api
    append_tags_value = options.append_tags_value
    
    x, tags_field, identifiers_field = get_special_fields()
    update_map = defaultdict(dict)
    
    def update(book_id, field, value):
        if field == 'isbn':  # the database keeps the ISBN with the identifiers
            field, value = 'identifiers', {'isbn': value}
        if field in identifiers_field:
            src = update_map[field].get(book_id) or db.field_for(field, book_id)
            src.update(value)
            value = src
        
        if field in tags_field and append_tags_value:
            src = db.field_for(field, book_id)
            if field == 'authors':
                if src == unknown_author():
                    src = ()
                if value == unknown_author():
                    value = ()
            lst = list(src)
            for a in value:
                if a not in lst:
                    lst.append(a)
            value = tuple(lst)
            
        update_map[field][book_id] = value
    
    for row in data:
        for id in sorted(row.book_ids):
            for k,v in row.data.items():
                update(id, k, v)
    
    return update_map


def update_library_data(update_map: Dict[str, Dict[str, DataCell]], options: OptionsUpdate) -> Set[int]:
    db = current_db().new_api
    allow_case_change = not options.dont_change_case
    series_with_index = options.series_with_index
    
    series_field, x, x = get_special_fields()
    # ensure that the series index are updated after the series name
    update_index_map = uim = defaultdict(dict)
    for series in series_field:
        index = f'{series}_index'
        update_index_map[index] = update_map.pop(index, {})
    
    # series field allway try to parse with index format
    # sanitize the value if contain bracket []
    if not series_with_index:
        for field, value_map in update_map.items():
            if field not in series_field:
                continue
            index = f'{field}_index'
            for k,v in filter(lambda x: x[1] and '[' in x[1], value_map.items()):
                i = uim[index].get(k)
                if i is None:
                    i = db.field_for(index, k)
                if i is None:
                    i = 1.0
                value_map[k] = f'{v} [{i}]'
    
    update_map = {k:v for k,v in update_map.items() if v}
    update_index_map = {k:v for k,v in update_index_map.items() if v}
    
    updated_ids = set()
    with db.write_lock, db.backend.conn:
        for field, value_map in update_map.items():
            # 'title_sort' is a common alt name for the field, but updating the database accept only 'sort'
            if field == 'title_sort':
                field = 'sort'
            updated_ids.update(
                db.set_field(field, value_map, allow_case_change=allow_case_change, do_path_update=True)
            )
        for field, value_map in update_index_map.items():
            updated_ids.update(
                db.set_field(field, value_map, allow_case_change=allow_case_change, do_path_update=True)
            )
    return updated_ids
