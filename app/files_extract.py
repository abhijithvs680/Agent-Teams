"""Bounded document extraction and image preparation for agent messages."""
from __future__ import annotations

import base64
import io
import zipfile
from pathlib import PurePosixPath
from xml.etree import ElementTree as ET

from PIL import Image
from pypdf import PdfReader

MAX_BYTES = 50 * 1024 * 1024
MAX_EXPANDED = 250 * 1024 * 1024  # an Office file's unzipped size (zip-bomb guard)
MAX_TEXT = 100_000
MAX_FILES = 5
TEXT_EXTENSIONS = {'.txt', '.md', '.csv', '.tsv', '.json', '.yaml', '.yml', '.xml', '.html', '.css', '.js', '.jsx', '.ts', '.tsx', '.py', '.sql', '.log'}
SUPPORTED = TEXT_EXTENSIONS | {'.pdf', '.docx', '.xlsx', '.png', '.jpg', '.jpeg', '.webp'}
Image.MAX_IMAGE_PIXELS = 20_000_000


def extract(name: str, data) -> tuple[str, str]:
    """Return model content kind and text/data URI. Never execute document content.
    `data` is bytes or a binary file (read from its start; large uploads are spooled to disk)."""
    suffix = PurePosixPath(name.lower()).suffix
    if suffix not in SUPPORTED:
        raise ValueError('Unsupported file type. Use PDF, DOCX, XLSX, text/data files, PNG, JPEG or WebP.')
    source = io.BytesIO(data) if isinstance(data, (bytes, bytearray, memoryview)) else data
    size = source.seek(0, io.SEEK_END)
    source.seek(0)
    if not size or size > MAX_BYTES:
        raise ValueError('Each attachment must be nonempty and no larger than 50 MB.')
    if suffix in {'.png', '.jpg', '.jpeg', '.webp'}:
        with Image.open(source) as image:
            if image.width * image.height > Image.MAX_IMAGE_PIXELS:
                raise ValueError('Image is too large. Use an image under 20 megapixels.')
            image.thumbnail((1800, 1800))
            image = image.convert('RGB')
            output = io.BytesIO()
            image.save(output, format='JPEG', quality=90)
        return 'image', 'data:image/jpeg;base64,' + base64.b64encode(output.getvalue()).decode('ascii')
    if suffix == '.pdf':
        reader = PdfReader(source)
        if reader.is_encrypted or len(reader.pages) > 100:
            raise ValueError('Use an unlocked PDF with at most 100 pages.')
        pages = [page.extract_text() or '' for page in reader.pages]
        text = '\n\n'.join(f'Page {index + 1}\n{page}' for index, page in enumerate(pages))
        if not any(page.strip() for page in pages):
            raise ValueError('This PDF has no extractable text. Attach its pages as images or use a searchable PDF.')
    elif suffix in {'.docx', '.xlsx'}:
        with zipfile.ZipFile(source) as archive:
            if sum(item.file_size for item in archive.infolist()) > MAX_EXPANDED:
                raise ValueError('The document expands beyond the 250 MB processing limit.')
            if suffix == '.docx':
                root = ET.fromstring(archive.read('word/document.xml'))
                text = '\n'.join(''.join(node.itertext()) for node in root.iter('{http://schemas.openxmlformats.org/wordprocessingml/2006/main}p'))
            else:
                namespace = {'s': 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'}
                strings = []
                if 'xl/sharedStrings.xml' in archive.namelist():
                    strings = [''.join(node.itertext()) for node in ET.fromstring(archive.read('xl/sharedStrings.xml')).findall('s:si', namespace)]
                lines = []
                for filename in archive.namelist():
                    if not (filename.startswith('xl/worksheets/sheet') and filename.endswith('.xml')):
                        continue
                    lines.append(filename)
                    root = ET.fromstring(archive.read(filename))
                    for row in root.findall('.//s:row', namespace):
                        cells = []
                        for cell in row.findall('s:c', namespace):
                            value = cell.findtext('s:v', '', namespace)
                            if cell.get('t') == 's':
                                value = strings[int(value)]
                            elif cell.get('t') == 'inlineStr':
                                value = ''.join(cell.find('s:is', namespace).itertext())
                            formula = cell.findtext('s:f', '', namespace)
                            cells.append(f'{cell.get("r", "")}: {value}' + (f' (formula {formula})' if formula else ''))
                        lines.append(' | '.join(cells))
                text = '\n'.join(lines)
    else:
        if size > MAX_TEXT * 4:  # more bytes than 100,000 characters can take in any encoding
            raise ValueError('The file contains more than 100,000 text characters. Split it into smaller files.')
        data = source.read()
        try:
            text = data.decode('utf-8-sig')
        except UnicodeDecodeError:
            text = data.decode('utf-16')
        if '\x00' in text:
            raise ValueError('This file contains binary data. Attach a supported document or UTF-8 text file.')
    if not text.strip():
        raise ValueError('The file contains no readable text.')
    if len(text) > MAX_TEXT:
        raise ValueError('The file contains more than 100,000 text characters. Split it into smaller files.')
    return 'text', text
