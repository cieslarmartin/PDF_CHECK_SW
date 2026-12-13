# pdf_checker.py
# PDF kontrolní funkce pro desktop agenta
# Převzato z PDF DokuCheck PRO v38

import re
import os
import hashlib
from datetime import datetime

try:
    from tsa_registry import is_tsa_issuer_qualified
except ImportError:
    def is_tsa_issuer_qualified(tsa_issuer):
        return False


def check_pdfa_version(content):
    """Zjistí verzi PDF/A"""
    try:
        patterns = [
            (rb"pdfaid:part=['\"]?3", 3),
            (rb'pdfaid:part>3<', 3),
            (rb"pdfaid:part=['\"]?2", 2),
            (rb'pdfaid:part>2<', 2),
            (rb"pdfaid:part=['\"]?1", 1),
            (rb'pdfaid:part>1<', 1),
        ]
        for pattern, version in patterns:
            if re.search(pattern, content, re.IGNORECASE):
                return version, 'OK' if version == 3 else 'FAIL'
        if b'PDF/A-3' in content: return 3, 'OK'
        if b'PDF/A-2' in content: return 2, 'FAIL'
        if b'PDF/A-1' in content: return 1, 'FAIL'
        return None, 'FAIL'
    except:
        return None, 'FAIL'


def _extract_tsa_issuer_from_pkcs7(pkcs7, tsa_oid):
    """Z PKCS7 (obsahující RFC3161 timestamp) vybere první CN za TSTInfo OID jako jméno TSA. Vrací řetězec nebo '—'.
    Pro TSA issuer se nepoužívá filtr ca_keywords – chceme zobrazit přesně název TSA (např. PostSignum TSA 4)."""
    try:
        idx = pkcs7.find(tsa_oid)
        if idx < 0:
            return '—'
        tail_hex = pkcs7[idx:].hex()
        found = []
        for typ in ['0c', '13', '1e']:
            for length in range(5, 80):
                hex_len = format(length, '02x')
                pattern = f'0603550403{typ}{hex_len}([0-9a-f]{{{length*2}}})'
                for m in re.finditer(pattern, tail_hex, re.I):
                    try:
                        raw = bytes.fromhex(m.group(1))
                        cn = raw.decode('utf-16-be', errors='ignore') if typ == '1e' else raw.decode('utf-8', errors='ignore')
                        if len(cn) > 2:
                            found.append((m.start(), cn))
                    except Exception:
                        pass
        if found:
            found.sort(key=lambda x: x[0])
            return found[0][1].strip() or '—'
    except Exception:
        pass
    return '—'


CA_KEYWORDS = [
    'postsignum', 'root', 'qca', 'tsa', 'tsu', 'ocsp', 'acaeid',
    'qualified ca', 'i.ca', 'eidentity', 'issř', 'aca ', 'certificate'
]


def _decode_asn1_string(typ, hex_val):
    raw = bytes.fromhex(hex_val)
    if typ == '1e':
        return raw.decode('utf-16-be', errors='ignore')
    return raw.decode('utf-8', errors='ignore')


def _extract_oid_strings(pkcs7_hex, oid_hex, allow_othername_wrap=False):
    """Najde řetězce za OID (UTF8/Printable/BMP, vč. long-form délky 0x81).

    allow_othername_wrap: u SAN OtherName (např. description 2.5.4.13) může být
    mezi OID a řetězcem kontextový wrapper a0XX.
    """
    found = []
    wrap = r'(?:a0[0-9a-f]{2})?' if allow_othername_wrap else ''
    for typ in ('0c', '13', '1e'):
        # long-form length 0x81
        for m in re.finditer(oid_hex + wrap + typ + r'81([0-9a-f]{2})', pkcs7_hex, re.I):
            length = int(m.group(1), 16)
            start = m.end()
            data = pkcs7_hex[start:start + length * 2]
            if len(data) != length * 2:
                continue
            try:
                found.append((m.start(), _decode_asn1_string(typ, data)))
            except Exception:
                pass
        for length in range(1, 200):
            hex_len = format(length, '02x')
            pat = oid_hex + wrap + typ + hex_len + f'([0-9a-f]{{{length * 2}}})'
            for m in re.finditer(pat, pkcs7_hex, re.I):
                try:
                    found.append((m.start(), _decode_asn1_string(typ, m.group(1))))
                except Exception:
                    pass
    found.sort(key=lambda x: x[0])
    # unique by text, keep first
    out, seen = [], set()
    for pos, t in found:
        if t not in seen:
            seen.add(t)
            out.append(t)
    return out


def _parse_auth_from_description(text):
    """Z SAN description: číslo autorizace, rozsah, typ textu."""
    if not text:
        return None, None, None
    num = None
    m = re.search(r'č[ií]slo\s+autorizace:\s*(\d{4,7})', text, re.I)
    if m:
        num = m.group(1)
    scope = None
    m2 = re.search(r'rozsah\s+autorizace:\s*([a-z0-9]+)', text, re.I)
    if m2:
        scope = m2.group(1)
    auth_type = None
    m3 = re.match(r'\s*([^,]+)', text)
    if m3:
        auth_type = m3.group(1).strip() or None
    return num, scope, auth_type


def _fold_czech(s):
    return (
        (s or '').lower()
        .replace('ě', 'e').replace('š', 's').replace('č', 'c').replace('ř', 'r')
        .replace('ž', 'z').replace('ý', 'y').replace('á', 'a').replace('í', 'i')
        .replace('é', 'e').replace('ú', 'u').replace('ů', 'u')
    )


def _infer_chamber_type(org_texts, san_texts, number):
    """ČKA / ČKAIT / ČKZ z O a SAN; délka čísla jen fallback."""
    blob = _fold_czech(' '.join([*(org_texts or []), *(san_texts or [])]))
    if any(k in blob for k in ('zememer', 'ckz', 'komora zememer')):
        return 'ČKZ'
    if 'architekt' in blob or 'komora architekt' in blob:
        return 'ČKA'
    if 'ckait' in blob:
        return 'ČKAIT'
    if 'autorizovany inzenyr' in blob and 'zememer' not in blob:
        return 'ČKAIT'
    if number and re.match(r'^\d{4,7}$', number):
        return 'ČKAIT' if len(number) >= 6 else 'ČKA'
    return None


def format_authorization_display(signature_type, ckait_number):
    """Složí text sloupce Autorizace, např. 'ČKZ 2920'."""
    num = (ckait_number or '').strip()
    if not num or num == '—':
        return '—'
    st = (signature_type or '').strip()
    if st:
        return f'{st} {num}'
    return num


def _parse_verification_number(location_text):
    if not location_text:
        return '—'
    m = re.search(r'č[ií]slo\s+ov[eě][rř]en[ií]:\s*([\d./]+)', str(location_text), re.I)
    if m:
        return m.group(1).strip()
    return '—'


def _normalize_pdf_name(val):
    """Normalizuje PDF jméno (/ETSI.RFC3161 → ETSI.RFC3161)."""
    if val is None:
        return ''
    s = str(val).strip()
    if s.startswith('/'):
        s = s[1:]
    return s


def _classify_signature_type(v_dict):
    """Určí SIGNATURE vs DOCUMENT_TIMESTAMP z PDF slovníku podpisu/razítka."""
    if _normalize_pdf_name(v_dict.get('/Type')) == 'DocTimeStamp':
        return 'DOCUMENT_TIMESTAMP'
    subfilter = _normalize_pdf_name(v_dict.get('/SubFilter'))
    if subfilter == 'ETSI.RFC3161':
        return 'DOCUMENT_TIMESTAMP'
    if subfilter in ('adbe.pkcs7.detached', 'ETSI.CAdES.detached'):
        return 'SIGNATURE'
    return 'SIGNATURE'


def _extract_tsa_issuer_from_timestamp_token(pkcs7):
    """Extrahuje název TSA z PKCS7 samostatného časového razítka dokumentu (DocTimeStamp)."""
    if not pkcs7 or len(pkcs7) < 50:
        return '—'
    try:
        tsa_oid = bytes.fromhex('060b2a864886f70d010910020e')
        issuer = _extract_tsa_issuer_from_pkcs7(pkcs7, tsa_oid)
        if issuer != '—':
            return issuer
        pkcs7_hex = pkcs7.hex()
        found_cns = []
        for typ in ['0c', '13', '1e']:
            for length in range(5, 80):
                hex_len = format(length, '02x')
                pattern = f'0603550403{typ}{hex_len}([0-9a-f]{{{length*2}}})'
                for m in re.finditer(pattern, pkcs7_hex, re.I):
                    try:
                        raw = bytes.fromhex(m.group(1))
                        cn = raw.decode('utf-16-be', errors='ignore') if typ == '1e' else raw.decode('utf-8', errors='ignore')
                        cn = cn.strip()
                        if len(cn) > 3:
                            low = cn.lower()
                            score = (10 if ('tsa' in low or 'tsu' in low) else 0) + (
                                5 if any(k in low for k in ('postsignum', 'i.ca', 'eidentity')) else 0
                            )
                            found_cns.append((score, m.start(), cn))
                    except Exception:
                        pass
        if found_cns:
            found_cns.sort(key=lambda x: (-x[0], x[1]))
            return found_cns[0][2] or '—'
    except Exception:
        pass
    return '—'


def _extract_generalized_time_from_pkcs7(pkcs7):
    """Najde GeneralizedTime v PKCS7 a vrátí YYYY-MM-DD HH:MM."""
    try:
        text = pkcs7.decode('latin-1', errors='ignore')
        m = re.search(r'(\d{14})Z', text)
        if m:
            d = m.group(1)
            return f"{d[:4]}-{d[4:6]}-{d[6:8]} {d[8:10]}:{d[10:12]}"
    except Exception:
        pass
    return '—'


def _fill_doc_timestamp_from_pkcs7(pkcs7, sig_info):
    """Vyplní metadata samostatného časového razítka dokumentu (ETSI.RFC3161 / DocTimeStamp)."""
    if not pkcs7 or len(pkcs7) < 50:
        return
    try:
        issuer = _extract_tsa_issuer_from_timestamp_token(pkcs7)
        sig_info['tsa_issuer'] = issuer
        sig_info['signer'] = '—'
        sig_info['ckait'] = '—'
        if issuer != '—':
            sig_info['tsa'] = 'TSA'
            sig_info['timestamp_valid'] = True
            sig_info['valid'] = True
            sig_info['certificate_valid'] = True
        if sig_info.get('date', '—') == '—':
            date = _extract_generalized_time_from_pkcs7(pkcs7)
            if date != '—':
                sig_info['date'] = date
    except Exception:
        pass


def _file_level_tsa_status(signatures):
    """File-level stav razítka – pouze z objektů typu SIGNATURE (ne DocTimeStamp)."""
    signature_objs = [s for s in signatures if s.get('type') == 'SIGNATURE']
    if not signature_objs:
        return 'NONE'
    if all(s.get('timestamp_valid') for s in signature_objs):
        return 'TSA'
    if any(s.get('timestamp_valid') for s in signature_objs):
        return 'PARTIAL'
    if any(s.get('tsa') == 'LOCAL' or (s.get('date') or '—') != '—' for s in signature_objs):
        return 'LOCAL'
    return 'NONE'


def _compute_orphan_document_timestamp(signatures):
    """True pokud existuje platné razítko dokumentu, ale žádný podpis nemá vložené TSA."""
    signature_objs = [s for s in signatures if s.get('type') == 'SIGNATURE']
    doc_ts = [s for s in signatures if s.get('type') == 'DOCUMENT_TIMESTAMP']
    has_embedded_tsa = any(s.get('timestamp_valid') for s in signature_objs)
    has_valid_doc_ts = any(s.get('valid') for s in doc_ts)
    return bool(has_valid_doc_ts and not has_embedded_tsa)


_INTEGRITY_WARNING = (
    'Časové razítko nekryje tento soubor – podpis byl po razítkování změněn nebo přeuložen.'
)
_MESSAGE_DIGEST_OID = bytes.fromhex('06092a864886f70d010904')


def _build_signature_warnings(signatures):
    """Sestaví seznam varování k podpisům/razítkům."""
    warnings = []
    if any(s.get('integrity_ok') is False for s in signatures):
        warnings.append(_INTEGRITY_WARNING)
    if _compute_orphan_document_timestamp(signatures):
        warnings.append('Časové razítko není vloženo do podpisu (razítko dokumentu je samostatně).')
    return warnings


def _extract_message_digest(pkcs7):
    """Vrátí otisk z podepsaného atributu messageDigest, nebo None."""
    if not pkcs7:
        return None
    idx = 0
    oid_len = len(_MESSAGE_DIGEST_OID)
    while True:
        i = pkcs7.find(_MESSAGE_DIGEST_OID, idx)
        if i < 0:
            return None
        j = i + oid_len
        if j + 4 <= len(pkcs7) and pkcs7[j] == 0x31:
            set_len = pkcs7[j + 1]
            inner = j + 2
            if set_len < 128 and inner < len(pkcs7) and pkcs7[inner] == 0x04:
                hlen = pkcs7[inner + 1]
                start = inner + 2
                if hlen in (20, 32, 48, 64) and start + hlen <= len(pkcs7):
                    return pkcs7[start:start + hlen]
        idx = i + 1


def _hash_for_digest(data, digest):
    n = len(digest)
    if n == 32:
        return hashlib.sha256(data).digest()
    if n == 20:
        return hashlib.sha1(data).digest()
    if n == 48:
        return hashlib.sha384(data).digest()
    if n == 64:
        return hashlib.sha512(data).digest()
    return None


def _contents_to_bytes(contents_obj):
    if contents_obj is None:
        return b''
    raw = None
    if hasattr(contents_obj, 'get_object'):
        try:
            raw = contents_obj.get_object()
        except Exception:
            raw = None
    if raw is None and hasattr(contents_obj, 'original_bytes'):
        raw = contents_obj.original_bytes
    if isinstance(raw, (bytes, bytearray)):
        return bytes(raw)
    if isinstance(contents_obj, (bytes, bytearray)):
        return bytes(contents_obj)
    return b''


def _iter_signature_values(reader):
    """Slovníky /V ve stejném pořadí jako extract_signatures_via_reader."""
    catalog = getattr(reader, 'trailer', None) and reader.trailer.get('/Root') or getattr(reader, 'root_object', None)
    if catalog is None:
        return []
    catalog = _resolve_obj(catalog, reader)
    if not catalog or '/AcroForm' not in catalog:
        return []
    acro = _resolve_obj(catalog['/AcroForm'], reader)
    if not acro or '/Fields' not in acro:
        return []
    values = []
    for f_ref in acro.get('/Fields') or []:
        f = _resolve_obj(f_ref, reader)
        if not f:
            continue
        ft = f.get('/FT')
        if ft is not None and str(ft) != '/Sig':
            continue
        v = f.get('/V')
        if v is None:
            continue
        v_dict = _resolve_obj(v, reader)
        if not v_dict:
            continue
        values.append(v_dict)
    return values


def _mark_signature_not_covering(sig):
    sig['integrity_ok'] = False
    sig['timestamp_valid'] = False
    sig['valid'] = False
    sig['certificate_valid'] = False


def _apply_signature_integrity(signatures, file_bytes, reader):
    """Porovná otisk v podpisu s bajty podle /ByteRange.

    Když otisk nejde přečíst, podpis se nemění. Když otisk nesedí, nebo poslední
    podpis nekryje konec souboru, razítko ani platnost podpisu neplatí.
    """
    if not signatures or not file_bytes or reader is None:
        return
    try:
        values = _iter_signature_values(reader)
    except Exception:
        return
    if len(values) != len(signatures):
        return
    file_len = len(file_bytes)
    last_sig_index = None
    for i, sig in enumerate(signatures):
        if sig.get('type') == 'SIGNATURE':
            last_sig_index = i
    for i, (sig, v_dict) in enumerate(zip(signatures, values)):
        if sig.get('type') != 'SIGNATURE':
            continue
        try:
            br = v_dict.get('/ByteRange')
            if br is None:
                continue
            a, b, c, d = (int(x) for x in br)
            end = c + d
            if min(a, b, c, d) < 0 or a + b > c or end > file_len:
                _mark_signature_not_covering(sig)
                continue
            pkcs = _contents_to_bytes(v_dict.get('/Contents'))
            digest = _extract_message_digest(pkcs)
            if not digest:
                continue
            signed = file_bytes[a:a + b] + file_bytes[c:c + d]
            got = _hash_for_digest(signed, digest)
            if got is None or got != digest:
                _mark_signature_not_covering(sig)
                continue
            if i == last_sig_index:
                tail = file_bytes[end:]
                if tail and tail.strip(b' \t\r\n'):
                    _mark_signature_not_covering(sig)
                    continue
            sig['integrity_ok'] = True
        except Exception:
            continue


def _fill_sig_info_from_pkcs7(pkcs7, sig_info, m_date=None):
    """Vyplní signer, ckait, tsa, signature_type, ckait_source, auth_scope z PKCS7."""
    if not pkcs7 or len(pkcs7) < 50:
        return
    try:
        pkcs7_hex = pkcs7.hex()
        tsa_oid = bytes.fromhex('060b2a864886f70d010910020e')
        if tsa_oid in pkcs7:
            sig_info['tsa'] = 'TSA'
            sig_info['timestamp_valid'] = True
            sig_info['tsa_issuer'] = _extract_tsa_issuer_from_pkcs7(pkcs7, tsa_oid)
        elif m_date:
            sig_info['tsa'] = 'LOCAL'
            sig_info['timestamp_valid'] = False

        sig_info.setdefault('ckait_source', None)
        sig_info.setdefault('auth_scope', None)
        sig_info.setdefault('verification_number', sig_info.get('verification_number', '—'))

        # 1) Subject OU – číslo autorizace (varianta A)
        for length in (7, 6, 5, 4):
            if sig_info.get('ckait', '—') != '—':
                break
            hex_len = format(length, '02x')
            ou_pattern = f'060355040b(?:0c|13){hex_len}([0-9a-f]{{{length * 2}}})'
            ou_match = re.search(ou_pattern, pkcs7_hex, re.I)
            if ou_match:
                try:
                    value = bytes.fromhex(ou_match.group(1)).decode('utf-8', errors='ignore')
                    if re.match(rf'^\d{{{length}}}$', value):
                        sig_info['ckait'] = value
                        sig_info['ckait_source'] = 'subject_ou'
                except Exception:
                    pass

        org_texts = _extract_oid_strings(pkcs7_hex, '060355040a')
        san_descs = _extract_oid_strings(pkcs7_hex, '060355040d', allow_othername_wrap=True)
        san_auth_texts = []
        for desc in san_descs:
            if 'autoriz' in desc.lower() or 'číslo autorizace' in desc.lower() or 'cislo autorizace' in _fold_czech(desc):
                san_auth_texts.append(desc)
                num, scope, auth_type = _parse_auth_from_description(desc)
                if sig_info.get('ckait', '—') == '—' and num:
                    sig_info['ckait'] = num
                    sig_info['ckait_source'] = 'san_description'
                if scope and not sig_info.get('auth_scope'):
                    sig_info['auth_scope'] = scope
                if auth_type and not sig_info.get('auth_type'):
                    sig_info['auth_type'] = auth_type

        chamber = _infer_chamber_type(org_texts, san_auth_texts or san_descs, sig_info.get('ckait'))
        if chamber:
            sig_info['signature_type'] = chamber

        found_cns = []
        for typ in ['0c', '13', '1e']:
            for length in range(5, 80):
                hex_len = format(length, '02x')
                pattern = f'0603550403{typ}{hex_len}([0-9a-f]{{{length * 2}}})'
                for cn_match in re.finditer(pattern, pkcs7_hex, re.I):
                    try:
                        raw_bytes = bytes.fromhex(cn_match.group(1))
                        cn = raw_bytes.decode('utf-16-be', errors='ignore') if typ == '1e' else raw_bytes.decode('utf-8', errors='ignore')
                        if len(cn) > 3:
                            is_ca = any(kw in cn.lower() for kw in CA_KEYWORDS)
                            has_space = ' ' in cn
                            found_cns.append({'name': cn, 'is_ca': is_ca, 'has_space': has_space, 'position': cn_match.start()})
                    except Exception:
                        pass
        best_cn = None
        for cn_info in sorted(found_cns, key=lambda x: (x['is_ca'], not x['has_space'], x['position'])):
            if not cn_info['is_ca']:
                best_cn = cn_info['name']
                break
        if best_cn:
            sig_info['signer'] = best_cn
        if sig_info.get('type') == 'DOCUMENT_TIMESTAMP':
            sig_info['valid'] = (sig_info.get('tsa_issuer', '—') != '—')
            sig_info['certificate_valid'] = sig_info['valid']
        else:
            sig_info['valid'] = (sig_info.get('signer', '—') != '—' and sig_info.get('ckait', '—') != '—')
            sig_info['certificate_valid'] = sig_info['valid']
    except Exception:
        pass


def extract_signatures_via_reader(reader):
    """
    Extrahuje všechny podpisy ze struktury PDF (pypdf). Nezávisí na velikosti souboru – čte jen relevantní objekty.
    Vrací seznam dictů ve stejném formátu jako extract_all_signatures (index, signer, ckait, tsa, tsa_issuer, date, valid, type, ...).
    """
    signatures = []
    try:
        catalog = getattr(reader, 'trailer', None) and reader.trailer.get('/Root') or getattr(reader, 'root_object', None)
        if catalog is None:
            return signatures
        catalog = _resolve_obj(catalog, reader)
        if not catalog or '/AcroForm' not in catalog:
            return signatures
        acro = _resolve_obj(catalog['/AcroForm'], reader)
        if not acro or '/Fields' not in acro:
            return signatures
        fields = acro.get('/Fields') or []
        idx = 0
        for f_ref in fields:
            f = _resolve_obj(f_ref, reader)
            if not f:
                continue
            ft = f.get('/FT')
            if ft is not None and str(ft) != '/Sig':
                continue
            v = f.get('/V')
            if v is None:
                continue
            v_dict = _resolve_obj(v, reader)
            if not v_dict:
                continue
            idx += 1
            sig_info = {
                'index': idx,
                'signer': '—',
                'ckait': '—',
                'tsa': 'NONE',
                'tsa_issuer': '—',
                'date': '—',
                'valid': False,
                'signature_type': None,
                'ckait_source': None,
                'auth_scope': None,
                'verification_number': '—',
                'type': 'SIGNATURE',
                'timestamp_valid': False,
                'certificate_valid': False,
            }
            sig_info['type'] = _classify_signature_type(v_dict)
            m = v_dict.get('/M')
            if m is not None:
                m_str = str(m)
                d_match = re.search(r'D:(\d{14})', m_str)
                if d_match:
                    d = d_match.group(1)
                    sig_info['date'] = f"{d[:4]}-{d[4:6]}-{d[6:8]} {d[8:10]}:{d[10:12]}"
            loc = v_dict.get('/Location')
            if loc is not None:
                sig_info['verification_number'] = _parse_verification_number(loc)
            contents_obj = v_dict.get('/Contents')
            if contents_obj is not None:
                pkcs7 = None
                if hasattr(contents_obj, 'get_object'):
                    pkcs7 = contents_obj.get_object()
                elif hasattr(contents_obj, 'original_bytes'):
                    pkcs7 = contents_obj.original_bytes
                if isinstance(pkcs7, (bytes, bytearray)):
                    pkcs7 = bytes(pkcs7)
                    if sig_info['type'] == 'DOCUMENT_TIMESTAMP':
                        _fill_doc_timestamp_from_pkcs7(pkcs7, sig_info)
                    else:
                        _fill_sig_info_from_pkcs7(pkcs7, sig_info, m_date=sig_info.get('date'))
                elif isinstance(contents_obj, (str, bytes)):
                    raw = contents_obj if isinstance(contents_obj, bytes) else contents_obj.encode('latin-1')
                    if len(raw) > 10 and raw[:2] != b'30':
                        try:
                            pkcs7 = bytes.fromhex(raw.decode('ascii', errors='ignore'))
                            if sig_info['type'] == 'DOCUMENT_TIMESTAMP':
                                _fill_doc_timestamp_from_pkcs7(pkcs7, sig_info)
                            else:
                                _fill_sig_info_from_pkcs7(pkcs7, sig_info, m_date=sig_info.get('date'))
                        except Exception:
                            pass
            signatures.append(sig_info)
    except Exception:
        pass
    return signatures


def extract_all_signatures(content):
    """
    Extrahuje VŠECHNY podpisy z PDF

    STRATEGIE (v40 - robustní):
    1. PRIMÁRNĚ čte jméno z CN v PKCS7 certifikátu (vždy obsahuje správné jméno)
    2. FALLBACK na /Name pouze pokud CN nenajde platné jméno
    3. Filtruje systémové hodnoty (CA, TSA, OCSP, atd.)
    """
    signatures = []

    byteranges = list(re.finditer(rb'/ByteRange\s*\[([^\]]+)\]', content))

    # Klíčová slova pro filtrování systémových/CA certifikátů
    CA_KEYWORDS = [
        'postsignum', 'root', 'qca', 'tsa', 'tsu', 'ocsp', 'acaeid',
        'qualified ca', 'i.ca', 'eidentity', 'issř', 'aca ', 'certificate'
    ]

    # Špatné /Name hodnoty z CAD software (AutoCAD, Bluebeam, atd.)
    BAD_NAME_VALUES = [
        'cfg_0', 'default', 'auto', 'a_patt', 'not specified', 'format',
        'x_shbd', '_vykres', 'is_slaboproud', 'ep_x_legenda'
    ]

    for i, br in enumerate(byteranges):
        sig_info = {
            'index': i + 1,
            'signer': '—',
            'ckait': '—',
            'tsa': 'NONE',
            'tsa_issuer': '—',
            'date': '—',
            'valid': False,
            'signature_type': None,
            'ckait_source': None,
            'auth_scope': None,
            'verification_number': '—',
            'type': 'SIGNATURE',  # DOCUMENT_TIMESTAMP | SIGNATURE
        }

        br_pos = br.start()
        search_start = max(0, br_pos - 25000)
        search_end = min(len(content), br_pos + 50000)
        search_area = content[search_start:search_end]
        # SubFilter tohoto objektu: mezi koncem předchozího ByteRange a začátkem tohoto
        prev_end = byteranges[i - 1].end() if i > 0 else 0
        subfilter_window = content[prev_end:min(len(content), br_pos + 500)]

        # /SubFilter – rozlišení Document Timestamp vs. Digitální podpis (neovlivňuje FAIL u razítka)
        subfilter_match = re.search(rb'/SubFilter\s*/([^\s\[\]<>()/]+)', subfilter_window)
        type_match = re.search(rb'/Type\s*/([^\s\[\]<>()/]+)', subfilter_window)
        if type_match and type_match.group(1).decode('ascii', errors='ignore').strip() == 'DocTimeStamp':
            sig_info['type'] = 'DOCUMENT_TIMESTAMP'
        if subfilter_match:
            subfilter_val = subfilter_match.group(1).decode('ascii', errors='ignore').strip()
            if subfilter_val == 'ETSI.RFC3161':
                sig_info['type'] = 'DOCUMENT_TIMESTAMP'
            elif subfilter_val in ('adbe.pkcs7.detached', 'ETSI.CAdES.detached'):
                sig_info['type'] = 'SIGNATURE'

        # /M (datum) - načti vždy
        m_match = re.search(rb'/M\s*\(D:(\d{14})', search_area)
        if m_match:
            d = m_match.group(1).decode('ascii')
            sig_info['date'] = f"{d[:4]}-{d[4:6]}-{d[6:8]} {d[8:10]}:{d[10:12]}"

        # /Contents<hex> - PKCS7 data - PRIMÁRNÍ ZDROJ PRO JMÉNO
        contents_match = re.search(rb'/Contents\s*<([0-9a-fA-F]+)>', search_area)
        if contents_match:
            try:
                hex_data = contents_match.group(1).decode('ascii')
                pkcs7 = bytes.fromhex(hex_data)
                if sig_info['type'] == 'DOCUMENT_TIMESTAMP':
                    _fill_doc_timestamp_from_pkcs7(pkcs7, sig_info)
                else:
                    # /Location – číslo ověření (ne autorizace)
                    loc_match = re.search(rb'/Location\s*\(([^)]*)\)', search_area)
                    if loc_match:
                        try:
                            loc_raw = loc_match.group(1)
                            loc_txt = loc_raw.decode('utf-8', errors='ignore')
                            if not loc_txt or '\x00' in loc_txt[:4]:
                                loc_txt = loc_raw.decode('latin-1', errors='ignore')
                            sig_info['verification_number'] = _parse_verification_number(loc_txt)
                        except Exception:
                            pass
                    _fill_sig_info_from_pkcs7(pkcs7, sig_info, m_date=sig_info.get('date') if m_match else None)
            except Exception:
                pass

        # FALLBACK: /Name
        if sig_info['type'] != 'DOCUMENT_TIMESTAMP' and sig_info['signer'] == '—':
            all_names = list(re.finditer(rb'/Name\s*\(([^)]*)\)', search_area))
            best_name = None
            best_score = -100
            for name_match in all_names:
                raw_name = name_match.group(1)
                if raw_name.startswith(b'\xfe\xff'):
                    decoded = raw_name[2:].decode('utf-16-be', errors='ignore')
                    is_utf16 = True
                elif b'\x00' in raw_name[:10]:
                    decoded = raw_name.decode('utf-16-be', errors='ignore')
                    is_utf16 = True
                else:
                    decoded = None
                    for enc in ['utf-8', 'windows-1250', 'latin-1']:
                        try:
                            decoded = raw_name.decode(enc)
                            break
                        except Exception:
                            continue
                    is_utf16 = False
                if not decoded:
                    continue
                decoded = decoded.replace('\n', '').replace('\r', '').strip()
                if decoded.lower() in BAD_NAME_VALUES or len(decoded) < 4:
                    continue
                if '|' in decoded or decoded.startswith('ref_') or decoded.isdigit():
                    continue
                score = 0
                if is_utf16:
                    score += 20
                if ' ' in decoded:
                    score += 15
                if re.match(r'^(Ing\.|Mgr\.|Bc\.|Dr\.|akad\.|arch\.|MUDr\.|JUDr\.)', decoded):
                    score += 10
                score += min(len(decoded), 30) / 5
                score -= abs(name_match.start()) / 10000
                if score > best_score:
                    best_score = score
                    best_name = decoded
            if best_name:
                sig_info['signer'] = best_name

        # Validace: DOCUMENT_TIMESTAMP = platné, pokud máme TSA issuer; SIGNATURE = jméno + číslo autorizace
        if sig_info['type'] == 'DOCUMENT_TIMESTAMP':
            sig_info['valid'] = (sig_info.get('tsa_issuer', '—') != '—')
            sig_info['certificate_valid'] = sig_info['valid']
        else:
            sig_info['valid'] = (sig_info['signer'] != '—' and sig_info['ckait'] != '—')
            sig_info['certificate_valid'] = sig_info['valid']
        signatures.append(sig_info)
    return signatures


def check_signature_data(content):
    """Extrahuje informace o podpisech. Dokument je podepsaný, pokud má alespoň jeden objekt typu SIGNATURE s platnými daty."""
    result = {
        'has_signature': False,
        'signer_name': '—',
        'ckait_number': '—',
        'signatures': [],
        'sig_count': 0
    }
    try:
        if b'/Type /Sig' not in content and b'/Type/Sig' not in content:
            return result
        signatures = extract_all_signatures(content)
        result['signatures'] = signatures
        result['sig_count'] = len(signatures)
        # Jen objekty typu SIGNATURE rozhodují o „podepsanosti“; DOCUMENT_TIMESTAMP nikdy nezpůsobí FAIL
        signature_objs = [s for s in signatures if s.get('type') == 'SIGNATURE']
        result['has_signature'] = any(s.get('valid') for s in signature_objs)
        signers = list(dict.fromkeys([s['signer'] for s in signature_objs if s['signer'] != '—']))
        ckaits = list(dict.fromkeys([s['ckait'] for s in signature_objs if s['ckait'] != '—']))
        result['signer_name'] = ', '.join(signers) if signers else '—'
        result['ckait_number'] = ', '.join(ckaits) if ckaits else '—'
        return result
    except:
        return result


def check_timestamp(content):
    """Kontrola časového razítka u podpisů (ne u samostatných DocTimeStamp)."""
    try:
        if b'/Type /Sig' not in content and b'/Type/Sig' not in content:
            return 'NONE'
        signatures = extract_all_signatures(content)
        signature_objs = [s for s in signatures if s.get('type') == 'SIGNATURE']
        if not signature_objs:
            return 'NONE'
        return _file_level_tsa_status(signature_objs)
    except:
        return 'NONE'


def get_file_hash(filepath):
    """Vypočítá SHA256 hash souboru"""
    sha256 = hashlib.sha256()
    try:
        with open(filepath, 'rb') as f:
            for chunk in iter(lambda: f.read(4096), b""):
                sha256.update(chunk)
        return sha256.hexdigest()
    except:
        return None


def _resolve_obj(obj, reader):
    """Rozbalí indirect reference na reálný objekt (pypdf)."""
    if obj is None:
        return None
    try:
        if hasattr(obj, 'get_object'):
            return obj.get_object()
        if hasattr(reader, 'get_object') and hasattr(obj, 'indirect_reference'):
            return reader.get_object(obj.indirect_reference)
    except Exception:
        pass
    return obj


def is_pdf_locked_for_issr(reader):
    """
    Hloubková inspekce: zjistí, zda je PDF zamčeno pro ISSŘ (DocMDP Level 1).
    Kontroluje: 1) /Root/Perms/DocMDP, 2) /AcroForm/Fields /Sig: /Lock a /V -> /Reference -> /TransformParams.
    """
    try:
        catalog = reader.trailer.get("/Root") or getattr(reader, "root_object", None)
        if catalog is None:
            return False
        catalog = _resolve_obj(catalog, reader)
        if not catalog:
            return False

        # 1) Root check: /Perms/DocMDP – některá PDF definují zámek jen zde
        if "/Perms" in catalog:
            perms = _resolve_obj(catalog["/Perms"], reader)
            if perms and "/DocMDP" in perms:
                docmdp_ref = _resolve_obj(perms["/DocMDP"], reader)
                if docmdp_ref is not None:
                    params = docmdp_ref.get("/TransformParams")
                    if params is not None:
                        params = _resolve_obj(params, reader)
                        try:
                            if params is not None and params.get("/P") is not None and int(params.get("/P")) == 1:
                                return True
                        except (TypeError, ValueError):
                            pass
                    try:
                        if docmdp_ref.get("/P") is not None and int(docmdp_ref.get("/P")) == 1:
                            return True
                    except (TypeError, ValueError):
                        pass

        if "/AcroForm" not in catalog:
            return False
        acro = catalog["/AcroForm"]
        acro = _resolve_obj(acro, reader)
        if not acro or "/Fields" not in acro:
            return False
        fields = acro["/Fields"] or []
        for f_ref in fields:
            f = _resolve_obj(f_ref, reader)
            ft = f.get("/FT")
            if not f or (str(ft) if ft is not None else "") != "/Sig":
                continue
            # Přímý zámek pole
            lock = f.get("/Lock")
            if lock is not None:
                lock = _resolve_obj(lock, reader)
            if lock is not None:
                try:
                    p = lock.get("/P")
                    if p is not None and int(p) == 1:
                        return True
                except (TypeError, ValueError):
                    pass
            # TransformParams v referencích podpisu (/V -> /Reference -> /TransformParams)
            v = f.get("/V")
            if v is None:
                continue
            v_dict = _resolve_obj(v, reader)
            if not v_dict or "/Reference" not in v_dict:
                continue
            refs = v_dict.get("/Reference") or []
            for r_ref in refs:
                r_obj = _resolve_obj(r_ref, reader)
                if not r_obj:
                    continue
                tp = r_obj.get("/TransformParams")
                if tp is None:
                    continue
                params = _resolve_obj(tp, reader)
                try:
                    if params is not None and params.get("/P") is not None and int(params.get("/P")) == 1:
                        return True
                except (TypeError, ValueError):
                    pass
        return False
    except Exception:
        return False


def detect_docmdp_lock_via_reader(reader):
    """
    Detekce DocMDP přes strukturu PDF (AcroForm / Sig / Lock, TransformParams).
    Vrací {'locked': bool, 'level': int|None}. Použít preferenčně před byte-scanem.
    """
    try:
        if is_pdf_locked_for_issr(reader):
            return {'locked': True, 'level': 1}
        return {'locked': False, 'level': None}
    except Exception:
        return {'locked': False, 'level': None}


def detect_docmdp_lock(content):
    """
    Byte-scan fallback: prohledá min. 10 kB od každého výskytu /DocMDP.
    Vrací {'locked': bool, 'level': int|None}. Level 1 = nekompatibilní s ISSŘ.
    """
    try:
        if not content or b'/DocMDP' not in content:
            return {'locked': False, 'level': None}
        window_size = 10 * 1024  # 10 kB od každého /DocMDP
        start = 0
        while True:
            idx = content.find(b'/DocMDP', start)
            if idx < 0:
                break
            window = content[idx:idx + window_size]
            m1 = re.search(rb'/P\s+1(?:\s|>|\))', window)
            m2 = re.search(rb'/P\s+2(?:\s|>|\))', window)
            m3 = re.search(rb'/P\s+3(?:\s|>|\))', window)
            if m1 and (not m2 or m1.start() < m2.start()) and (not m3 or m1.start() < m3.start()):
                return {'locked': True, 'level': 1}
            if m2:
                return {'locked': False, 'level': 2}
            if m3:
                return {'locked': False, 'level': 3}
            start = idx + 1
        return {'locked': False, 'level': None}
    except Exception:
        return {'locked': False, 'level': None}


def analyze_pdf(content):
    """Kompletní analýza PDF. Status podpisu vychází pouze z objektů typu SIGNATURE (ne z DOCUMENT_TIMESTAMP)."""
    pdfa_version, pdfa_status = check_pdfa_version(content)
    sig_data = check_signature_data(content)
    docmdp = detect_docmdp_lock(content)
    signature_objs = [s for s in sig_data.get('signatures', []) if s.get('type') == 'SIGNATURE']
    if sig_data['has_signature'] and signature_objs:
        all_have_ckait = all(s['ckait'] != '—' for s in signature_objs)
        all_have_name = all(s['signer'] != '—' for s in signature_objs)
        sig_status = 'OK' if (all_have_ckait and all_have_name) else 'PARTIAL'
    elif sig_data['has_signature']:
        sig_status = 'PARTIAL'
    else:
        sig_status = 'FAIL'
    all_sigs = sig_data.get('signatures', [])
    auth_labels = []
    for s in signature_objs:
        if s.get('ckait', '—') != '—':
            auth_labels.append(format_authorization_display(s.get('signature_type'), s.get('ckait')))
    ckait_display = ', '.join(dict.fromkeys(auth_labels)) if auth_labels else '—'
    return {
        'pdfaVersion': pdfa_version,
        'pdfaStatus': pdfa_status,
        'sig': sig_status,
        'signer': sig_data['signer_name'],
        'ckait': ckait_display,
        'tsa': _file_level_tsa_status(all_sigs),
        'sig_count': len([s for s in all_sigs if s.get('type') == 'SIGNATURE']),
        'timestamp_count': len([s for s in all_sigs if s.get('type') == 'DOCUMENT_TIMESTAMP']),
        'signatures': all_sigs,
        'orphan_document_timestamp': _compute_orphan_document_timestamp(all_sigs),
        'warnings': _build_signature_warnings(all_sigs),
        'docmdp_level': docmdp['level'],
        'issr_compatible': not docmdp['locked'],
    }


def analyze_pdf_file(filepath):
    """Analýza PDF souboru z disku - vrací kompletní výsledky pro API. Kvalifikace TSA z lokálního whitelistu."""
    try:
        file_size = os.path.getsize(filepath)
        filename = os.path.basename(filepath)
        file_hash = get_file_hash(filepath)
        # Primárně podpisy a DocMDP ze struktury PDF (pypdf) – nezávisí na velikosti souboru
        sig_list_from_reader = []
        reader = None
        try:
            from pypdf import PdfReader
            reader = PdfReader(filepath)
            sig_list_from_reader = extract_signatures_via_reader(reader)
        except Exception:
            pass
        with open(filepath, 'rb') as f:
            if file_size <= 2 * 1024 * 1024:
                content = f.read()
            else:
                content = f.read(512 * 1024)
                f.seek(-1024 * 1024, 2)
                content += f.read()
        analysis = analyze_pdf(content)
        # Přepsat podpisy z readeru, pokud jsme nějaké získali (nezávisí na chunku)
        if sig_list_from_reader:
            signature_objs = [s for s in sig_list_from_reader if s.get('type') == 'SIGNATURE']
            analysis['signatures'] = sig_list_from_reader
            analysis['sig_count'] = len(signature_objs)
            analysis['timestamp_count'] = len(sig_list_from_reader) - len(signature_objs)
            if signature_objs:
                all_have_ckait = all(s.get('ckait', '—') != '—' for s in signature_objs)
                all_have_name = all(s.get('signer', '—') != '—' for s in signature_objs)
                analysis['sig'] = 'OK' if (all_have_ckait and all_have_name) else 'PARTIAL'
                analysis['signer'] = signature_objs[0].get('signer', '—')
                bare = signature_objs[0].get('ckait', '—')
                st = signature_objs[0].get('signature_type')
                analysis['ckait'] = format_authorization_display(st, bare) if bare != '—' else '—'
                if len(signature_objs) > 1:
                    parts = []
                    for s in signature_objs:
                        b = s.get('ckait', '—')
                        if b != '—':
                            parts.append(format_authorization_display(s.get('signature_type'), b))
                    if parts:
                        analysis['ckait'] = ', '.join(dict.fromkeys(parts))
            else:
                analysis['sig'] = 'PARTIAL' if analysis.get('timestamp_count') else 'FAIL'
                analysis['signer'] = '—'
                analysis['ckait'] = '—'
            analysis['tsa'] = _file_level_tsa_status(sig_list_from_reader)
            analysis['orphan_document_timestamp'] = _compute_orphan_document_timestamp(sig_list_from_reader)
            analysis['warnings'] = _build_signature_warnings(sig_list_from_reader)
        # Preferenční detekce DocMDP přes strukturu PDF (AcroForm / Sig / Lock, TransformParams)
        if reader is not None:
            try:
                docmdp_reader = detect_docmdp_lock_via_reader(reader)
                analysis['docmdp_level'] = docmdp_reader['level']
                analysis['issr_compatible'] = not docmdp_reader['locked']
            except Exception:
                pass
        else:
            try:
                from pypdf import PdfReader
                reader = PdfReader(filepath)
                docmdp_reader = detect_docmdp_lock_via_reader(reader)
                analysis['docmdp_level'] = docmdp_reader['level']
                analysis['issr_compatible'] = not docmdp_reader['locked']
            except Exception:
                pass
        try:
            with open(filepath, 'rb') as bf:
                whole = bf.read()
            if reader is not None and analysis.get('signatures'):
                _apply_signature_integrity(analysis['signatures'], whole, reader)
                analysis['tsa'] = _file_level_tsa_status(analysis['signatures'])
                analysis['orphan_document_timestamp'] = _compute_orphan_document_timestamp(analysis['signatures'])
                analysis['warnings'] = _build_signature_warnings(analysis['signatures'])
        except Exception:
            pass
        pdf_format = {
            'is_pdf_a3': analysis['pdfaVersion'] == 3,
            'exact_version': f"PDF/A-{analysis['pdfaVersion']}" if analysis['pdfaVersion'] else "PDF (ne PDF/A)",
            'standard': "ISO 19005-3:2012" if analysis['pdfaVersion'] == 3 else None
        }
        signatures = []
        for sig in analysis.get('signatures', []):
            tsa_issuer = sig.get('tsa_issuer', '—')
            tsa_qualified = is_tsa_issuer_qualified(tsa_issuer) if tsa_issuer and tsa_issuer != '—' else False
            sig_type = sig.get('type', 'SIGNATURE')
            if sig_type == 'DOCUMENT_TIMESTAMP':
                display_name = 'Časové razítko dokumentu (' + (tsa_issuer if tsa_issuer != '—' else '—') + ')'
            else:
                display_name = sig.get('signer', '—')
            signatures.append({
                'index': sig.get('index', len(signatures) + 1),
                'type': sig_type,
                'valid': sig.get('valid', False),
                'name': display_name,
                'signer': sig.get('signer', '—'),
                'ckait_number': sig.get('ckait', '—'),
                'signature_type': sig.get('signature_type', None),
                'ckait_source': sig.get('ckait_source'),
                'auth_scope': sig.get('auth_scope'),
                'verification_number': sig.get('verification_number', '—'),
                'timestamp_valid': sig.get('timestamp_valid', False),
                'certificate_valid': sig.get('certificate_valid', False),
                'date': sig.get('date', '—'),
                'tsa_issuer': tsa_issuer,
                'tsa_qualified': tsa_qualified,
                'integrity_ok': sig.get('integrity_ok'),
            })
        docmdp_level = analysis.get('docmdp_level')
        issr_compatible = analysis.get('issr_compatible', True)
        orphan_ts = analysis.get('orphan_document_timestamp', False)
        warnings = analysis.get('warnings') or []
        sig_only_count = len([s for s in signatures if s.get('type') == 'SIGNATURE'])
        ts_only_count = len([s for s in signatures if s.get('type') == 'DOCUMENT_TIMESTAMP'])
        return {
            'success': True,
            'file_name': filename,
            'file_hash': file_hash,
            'file_size': file_size,
            'processed_at': datetime.now().isoformat(),
            'results': {
                'pdf_format': pdf_format,
                'signatures': signatures,
                'file_info': {'filename': filename, 'size': file_size, 'hash': file_hash},
                'docmdp_level': docmdp_level,
                'issr_compatible': issr_compatible,
                'orphan_document_timestamp': orphan_ts,
                'warnings': warnings,
                'signature_count': sig_only_count,
                'timestamp_count': ts_only_count,
            },
            'display': {
                'pdf_version': pdf_format['exact_version'],
                'is_pdf_a3': pdf_format['is_pdf_a3'],
                'signature_count': sig_only_count,
                'timestamp_count': ts_only_count,
                'signatures': signatures,
                'docmdp_level': docmdp_level,
                'issr_compatible': issr_compatible,
                'orphan_document_timestamp': orphan_ts,
                'warnings': warnings,
            }
        }
    except Exception as e:
        return {
            'success': False,
            'error': str(e),
            'file_name': os.path.basename(filepath) if filepath else 'unknown'
        }


def find_all_pdfs(folder_path):
    """Najde všechny PDF soubory ve složce a podsložkách"""
    pdf_files = []
    try:
        for root, dirs, files in os.walk(folder_path):
            for file in files:
                if file.lower().endswith('.pdf'):
                    full_path = os.path.join(root, file)
                    rel_path = os.path.relpath(full_path, folder_path).replace('\\', '/')
                    folder = os.path.dirname(rel_path).replace('\\', '/') or '.'
                    pdf_files.append({
                        'full_path': full_path,
                        'relative_path': rel_path,
                        'folder': folder,
                        'filename': file
                    })
    except Exception as e:
        print(f"Chyba při hledání PDF: {e}")
    return pdf_files


def analyze_multiple_pdfs(file_paths, progress_callback=None):
    """Analyzuje více PDF souborů najednou. Kvalifikace TSA z lokálního whitelistu."""
    results = []
    total = len(file_paths)
    for i, filepath in enumerate(file_paths, 1):
        try:
            if progress_callback:
                progress_callback(i, total, os.path.basename(filepath))
            result = analyze_pdf_file(filepath)
            results.append(result)
        except Exception as e:
            results.append({
                'success': False,
                'error': str(e),
                'file_name': os.path.basename(filepath)
            })
    return results


def analyze_folder(folder_path, progress_callback=None):
    """Analyzuje všechny PDF ve složce (rekurzivně). Kvalifikace TSA z lokálního whitelistu."""
    pdf_files = find_all_pdfs(folder_path)
    if not pdf_files:
        return {
            'folder_path': folder_path,
            'total_files': 0,
            'results': [],
            'error': 'Ve složce nebyly nalezeny žádné PDF soubory'
        }
    file_paths = [pdf['full_path'] for pdf in pdf_files]
    results = analyze_multiple_pdfs(file_paths, progress_callback)
    for i, result in enumerate(results):
        if i < len(pdf_files):
            result['folder'] = pdf_files[i]['folder']
            result['relative_path'] = pdf_files[i]['relative_path']
    return {
        'folder_path': folder_path,
        'total_files': len(pdf_files),
        'results': results
    }
