import base64
import datetime
import email
import email.header
import email.message
import email.utils
import fnmatch
import hashlib
import logging
import re
import sys
from dataclasses import dataclass
from html import escape
from io import BufferedWriter
from multiprocessing import Pool
from pathlib import Path
from typing import overload

from hurry.filesize import size  # type: ignore
from markdown import markdown
from weasyprint import CSS, HTML, URLFetcher

from . import security

logger = logging.getLogger(__name__)


@dataclass
class _Attachment:
    """Attachment metadata extracted from an email message.

    Attributes:
        name (str): Filename of the attachment (HTML-decoded and escaped).
        size (int): Size of the attachment in bytes.
        md5sum (str): MD5 hash hex digest for integrity verification.
    """

    name: str
    size: int
    md5sum: str


class _Email:
    """Parsed EML file with header, attachments, and rendered HTML content.

    Encapsulates a complete parsed email message including metadata,
    HTML-rendered content, and attachment information.

    Attributes:
        header (_Header): Parsed email header with from/to/subject/date fields.
        html (str): HTML-rendered email body content with embedded images.
        attachments (list[_Attachment]): List of attachment metadata.

    Args:
        msg (email.message.Message): Parsed email message object.
        logging_id (str | None): Optional identifier for logging context.

    Note:
        The constructor automatically extracts all content by calling
        _Header() and _walk_eml() internally.
    """

    def __init__(
        self, msg: email.message.Message, logging_id: str | None = None
    ):
        self.header = _Header(msg, logging_id)
        self.html, self.attachments = _walk_eml(msg, logging_id)


class _Header:
    """Parsed email header data with HTML rendering.

    Extracts and formats email metadata from an email.message.Message object.
    Handles encoded headers and converts them to HTML-safe strings.

    Attributes:
        from_addr (str): Sender address. Defaults to "Not decoded."
            if parsing fails.
        to_addr (str): Recipient address. Defaults to "Not decoded." if parsing
            fails.
        subject (str): Email subject. Defaults to "Not decoded." if parsing
            fails.
        html (str): HTML table representation of the header fields.
        formatted_date (str): Human-readable date string in format
            "YYYY-MM-DD, HH:MM". Defaults to "No date" if the date header is
            missing or malformed.
        date (datetime.datetime | None): Parsed datetime object from the Date
            header. None if date header is missing or unparseable.

    Note:
        Headers are decoded using email.header.decode_header() and HTML-escaped
        to prevent XSS vulnerabilities. UnicodeErrors during decoding are
        logged but don't stop processing.
    """

    from_addr = 'Not decoded.'
    to_addr = 'Not decoded.'
    subject = 'Not decoded.'
    html = 'Not decoded.'
    formatted_date = 'No date.'
    date = None

    def __init__(
        self, msg: email.message.Message, logging_id: str | None = None
    ):
        """Parse email message and extract header fields.

        Decodes From, To, Subject, and Date headers from the email message.
        Creates an HTML table representation of the header information.

        Args:
            msg (email.message.Message): The parsed email message object.
            logging_id (str | None): Optional identifier for logging context.

        Note:
            If header decoding fails with UnicodeError, the error is logged
            and the field retains its default value ("Not decoded.").
        """
        # Format email header
        # Decode headers if encoded
        try:
            self.from_addr = header_to_html(
                msg.get('from', 'No sender'), logging_id=logging_id
            )
            self.to_addr = header_to_html(
                msg.get('to', 'No recipient'), logging_id=logging_id
            )
            self.subject = header_to_html(
                msg.get('subject', 'No subject'), logging_id=logging_id
            )
        except UnicodeError as e:
            prefix = f'[{logging_id}] ' if logging_id else ''
            logger.error(f'{prefix}Failed to decode header field: {str(e)}')

        # Raw non-ASCII bytes can make the email parser return a Header.
        msg_date = msg.get('date', '')
        try:
            self.date = (
                email.utils.parsedate_to_datetime(str(msg_date))
                if msg_date
                else None
            )
        except (ValueError, OverflowError):
            self.date = None
        self.formatted_date = (
            self.date.strftime('%Y-%m-%d, %H:%M') if self.date else 'No date'
        )

        self.html = f"""
<table style="font-family: serif;
              margin-bottom: 20px;
              border-spacing: 1rem 0;
              text-align: left">
<tr><th scope="row">From:</th><td>{self.from_addr}</td></tr>
<tr><th scope="row">To:</th><td>{self.to_addr}</td></tr>
<tr><th scope="row">Date:</th><td>{self.formatted_date}</td></tr>
<tr><th scope="row">Subject:</th><td>{self.subject}</td></tr>
</table>
"""


def _embed_imgs(html_content: str, attachments: dict) -> str:
    """Embed inline images in HTML by replacing CID references with data URIs.

    Converts Content-ID (CID) references in HTML to inline data URIs,
    allowing images to be embedded directly in the PDF without external
    references.

    Processing:
        1. For each CID attachment collected during message walking
        2. Base64-encode the image bytes
        3. Create a data URI: data:{content_type};base64,{encoded_data}
        4. Replace all cid:{cid} references in HTML with the data URI

    Args:
        html_content (str): HTML content potentially containing cid: image
            references.
        attachments (dict): Dictionary mapping CID to attachment data. Each
            value should have 'content' (bytes), 'content_type' (str), and
            'filename' (str).

    Returns:
        str: HTML content with all CID references replaced by data URIs.

    Example:
        Before: <img src="cid:image001@example.com">
        After:  <img src="data:image/png;base64,iVBORw0KGgoAAAANSUhEUg...">
    """
    if html_content:
        for cid, attachment in attachments.items():
            content_type = attachment['content_type']
            content = base64.b64encode(attachment['content']).decode('utf-8')
            data_uri = f'data:{content_type};base64,{content}'

            # Replace CID references in HTML
            html_content = html_content.replace(f'cid:{cid}', data_uri)
    return html_content


def _decode_to_str(
    bytes_content: bytes, content_charset: str, content_transfer_encoding: str
) -> str:
    """Robustly decode bytes to string with fallback handling.

    Implements a multi-stage decoding strategy to handle various email content
    encodings, including malformed or misidentified charsets.

    Decoding Strategy:
        1. **Strict Decoding**: Attempts to decode using the specified charset
        2. **Fallback with Replace**: If strict decoding fails, uses 'replace'
            mode to substitute invalid bytes with � (U+FFFD REPLACEMENT
            CHARACTER)
        3. **Unicode Escape Handling**: Detects and processes unicode escape
            sequences like \\u00a0 or \\U00000000 that some email clients use

    Error Handling:
        - UnicodeDecodeError: Byte sequence invalid for specified charset
            → fallback
        - LookupError: Charset name unknown or not supported → fallback
        - Exception during escape decoding: Keep the 'replace' version

    Args:
        bytes_content (bytes): The raw byte content to decode.
        content_charset (str): The character encoding name (e.g., 'utf-8',
            'iso-8859-1').
        content_transfer_encoding (str): The content transfer encoding (e.g.,
            '8bit', 'binary'). Others may pop up:
            https://www.w3.org/Protocols/rfc1341/5_Content-Transfer-Encoding.html

    Returns:
        str: Decoded string content. May contain replacement characters (�) if
            original bytes were invalid for the specified encoding.

    Example:
        >>> _decode_to_str(b'Hello', 'utf-8', 'binary')
        'Hello'
        >>> _decode_to_str(b'\\xff\\xfe', 'utf-8', ')  # Invalid UTF-8
        '��'
    """
    decoded = ''

    if isinstance(bytes_content, bytes):
        logger.debug(f'bytes: {str(bytes_content)[:100]}...')
        logger.debug(f'charset: {content_charset}')

        # workaround for CPython's incorrect handling of native utf-8 with
        # 8-bit CTE
        # https://bugs.python.org/issue18271
        # https://github.com/python/cpython/issues/105285
        # https://github.com/python/cpython/pull/105306
        # Only apply raw-unicode-escape if UTF-8 decoding fails, to preserve
        # UTF-8 emoji
        if content_transfer_encoding == '8bit':
            try:
                # First try UTF-8 decoding (preserves emoji and other UTF-8
                # content)
                decoded = bytes_content.decode('utf-8')
                # If UTF-8 succeeds, we're done - skip the rest of the function
                return decoded
            except (UnicodeDecodeError, LookupError):
                # If UTF-8 fails, try the original raw-unicode-escape
                # workaround
                try:
                    decoded = bytes_content.decode(
                        'raw-unicode-escape', errors='strict'
                    )
                    bytes_content = decoded.encode()
                except (UnicodeDecodeError, UnicodeEncodeError):
                    pass
        try:
            # Attempt strict decoding
            decoded = bytes_content.decode(content_charset)
        except (UnicodeDecodeError, LookupError):
            # Fallback for binary data/mismatched charsets
            logger.warning(
                f'Strict decode failed for {content_charset}. Using '
                "'replace' mode."
            )
            decoded = bytes_content.decode(content_charset, errors='replace')

        # Handle unicode escape patterns (e.g., \u00a0)
        unicode_escape_pattern = r'\\u[0-9a-fA-F]{4}|\\U[0-9a-fA-F]{8}'
        try:
            if re.search(unicode_escape_pattern, decoded):
                decoded = decoded.encode('utf-8').decode('unicode-escape')
                logger.debug(f'unicode escaped decoded : {decoded[:100]}...')
        except Exception as e:
            # If escape decoding fails (common in binary noise), keep the
            # 'replace' version
            logger.debug(f'Unicode escape decoding skipped: {e}')

    return decoded


def _is_text_content(
    content_type: str, content_disposition: str | None
) -> bool:
    """Check if part is text content that should be rendered.

    Args:
        content_type: The MIME content type (e.g., 'text/plain', 'text/html')
        content_disposition: The content disposition (None, 'inline', etc.)

    Returns:
        True if the part is text content that should be included in the output.
    """
    text_types = {'text/plain', 'text/html'}
    valid_dispositions = (None, 'inline')
    return (
        content_type in text_types
        and content_disposition in valid_dispositions
    )


def _should_save_as_attachment(
    content_disposition: str | None, is_image: bool
) -> bool:
    """Determine if a part should be saved as an attachment.

    Args:
        content_disposition: The content disposition
            ('attachment', 'inline', etc.)
        is_image: Whether the content type starts with 'image/'

    Returns:
        True if the part should be saved to the attachments list.
    """
    return content_disposition == 'attachment' or (
        content_disposition == 'inline' and not is_image
    )


def _create_attachment(
    filename: str | None,
    payload: bytes,
    logging_id: str | None = None,
) -> _Attachment | None:
    """Create an _Attachment object from filename and payload.

    Args:
        filename: The original filename (will be HTML-escaped)
        payload: The binary content of the attachment
        logging_id (str | None): Optional identifier for logging context.

    Returns:
        _Attachment object with name, size, and MD5 hash,
            or None if no filename.
    """
    if not filename:
        return None
    filename = header_to_html(filename, logging_id=logging_id)
    filesize = sys.getsizeof(payload)
    _hash = hashlib.md5()
    _hash.update(payload)
    return _Attachment(name=filename, size=filesize, md5sum=_hash.hexdigest())


def _walk_eml(
    msg: email.message.Message, logging_id: str | None = None
) -> tuple[str, list[_Attachment]]:
    """Extract and process all MIME parts from an email message.

    Walks through all parts of a MIME multipart email message, extracting text
    content, handling attachments, and embedding inline images.

    Part Classification:
        For each MIME part, examines:
        - Content-Disposition: None, 'inline', or 'attachment'
        - Content-Type: 'text/plain', 'text/html', 'image/*', etc.
        - Payload: The actual content bytes

    Processing by Part Type:
        **Text Content (plain/html)**:
            - Conditions: content_type is text/plain or text/html AND
              (content_disposition is None OR 'inline')
            - Processing: Decode using _decode_to_str() and append to content
                strings
            - Note: Multiple text parts are concatenated (handles
                multipart/alternative)

        **Attachments and Inline Files**:
            - Conditions: content_disposition is 'attachment' OR 'inline'
            - Classification:
              1. Marked 'attachment': Always saved to attachment list
              2. Marked 'inline' + NOT image: Saved to attachment list
                  (e.g., .doc, .xls)
              3. Marked 'inline' + IS image: Used for rendering, optionally
                  saved
            - Metadata: Filename, size (bytes), MD5 hash

        **Inline Images**:
            - Extract Content-ID (CID) from headers
            - Store in cid_attachments with filename, binary content,
                content-type
            - Later embedded via embed_imgs() by replacing cid: references

    Final Assembly:
        - If HTML content exists: Embed inline images via embed_imgs()
        - If only plain text exists: Convert to HTML using Markdown parser
        - If no content: Returns empty string

    Args:
        msg (email.message.Message): The parsed email message to walk.
        logging_id (str | None): Optional identifier for logging context.

    Returns:
        tuple[str, list[_Attachment]]: A tuple of (html_content, attachments)
            where html_content is the rendered HTML and attachments is a list
            of _Attachment objects with metadata.

    Note:
        Skips parts with no payload or non-bytes payloads.
    """
    html_content = ''
    plain_text_content = ''
    cid_attachments = {}
    attachments: list[_Attachment] = list()

    for part in msg.walk():
        content_disposition = part.get_content_disposition()
        content_type = part.get_content_type()
        payload = part.get_payload(decode=True)

        # Skip invalid parts
        if not isinstance(payload, bytes) or not payload:
            continue

        # Handle text content
        if _is_text_content(content_type, content_disposition):
            decoded_payload = _decode_to_str(
                payload,
                part.get_content_charset() or 'utf-8',
                content_transfer_encoding=_get_cte(part),
            )
            if content_type == 'text/plain':
                plain_text_content += decoded_payload
            else:
                html_content += decoded_payload
            continue

        # Handle attachments and inline files
        if content_disposition in {'attachment', 'inline'}:
            filename = part.get_filename()
            is_image = content_type.startswith('image/')

            # Save as attachment if appropriate
            if _should_save_as_attachment(content_disposition, is_image) and (
                attachment := _create_attachment(
                    filename, payload, logging_id=logging_id
                )
            ):
                attachments.append(attachment)

            # Handle inline images for rendering
            if is_image and (cid := part.get('Content-ID')):
                cid = cid.strip('<>')
                cid_attachments[cid] = {
                    'filename': filename,
                    'content': payload,
                    'content_type': content_type,
                }

    html_content = (
        _embed_imgs(html_content, cid_attachments)
        if html_content
        else markdown(plain_text_content)
    )
    return (html_content, attachments)


def _get_output_base_path(
    date: datetime.datetime | None, subject: str, output_dir: Path
) -> Path:
    """Generate output PDF filename from email metadata.

    Creates a sanitized filename in the format: {date}-{subject}.pdf

    Sanitization:
        - Removes illegal filename characters: < > : " / \\ | ? *
        - Replaces spaces with underscores
        - Uses "nodate" prefix if date is None

    Args:
        date (datetime.datetime | None): Email date from header. None if not
            available.
        subject (str): Email subject line.
        output_dir (Path): Directory where the PDF will be saved.

    Returns:
        Path: Complete output path for the PDF file.

    Note:
        Does not check if the file exists or is writable. Use
        get_exclusive_outfile() to handle filename conflicts.

    Example:
        >>> _get_output_base_path(
            datetime(2024, 1, 15),
            "Meeting Notes",
            Path("/out")
        )
        Path('/out/2024-01-15-Meeting_Notes.pdf')
    """
    # Format date for filename prefix
    file_date = date.strftime('%Y-%m-%d') if date else 'nodate'

    # Create sanitized subject for filename
    safe_subject = re.sub(r'[<>:"/\\|?*]', '', subject)  # Remove illegal chars
    safe_subject = safe_subject.replace(
        ' ', '_'
    )  # Replace spaces with underscores

    # Create base output filename
    base_filename = f'{file_date}-{safe_subject}.pdf'
    output_path = output_dir / Path(base_filename)

    return output_path


def _get_exclusive_outfile(outfile_path: Path) -> BufferedWriter:
    """Open output file exclusively with automatic conflict resolution.

    Attempts to open the file with exclusive creation ('xb' mode). If the file
    already exists, automatically increments a counter suffix until an
    available filename is found: filename_1.pdf, filename_2.pdf, etc.

    Multiprocessing Safety:
        Uses exclusive creation to prevent race conditions when multiple
        processes try to write to the same filename. Ensures each process gets
        a unique file without overwriting.

    Args:
        outfile_path (Path): Desired output file path.

    Returns:
        BufferedWriter: Opened file object in binary write mode, ready for
            WeasyPrint's HTML.write_pdf() method.

    Raises:
        OSError: If opening a candidate fails for any reason other than the
            file already existing, such as a missing parent directory or
            insufficient permissions.

    Note:
        1. File is opened in binary mode ('xb') for compatibility with
            WeasyPrint. The exclusive flag ensures no existing file is
            overwritten.
        2. Do NOT forget to close the file!

    Example:
        If "report.pdf" exists:
        >>> _get_exclusive_outfile(Path("report.pdf"))
        <_io.BufferedWriter name='report_1.pdf'>
    """
    candidate = outfile_path
    counter = 0
    while True:
        try:
            return open(candidate, 'xb')  # noqa: SIM115
        except FileExistsError:
            counter += 1
            candidate = outfile_path.with_name(
                f'{outfile_path.stem}_{counter}{outfile_path.suffix}'
            )


def _get_filepaths(input_dir: Path) -> list[Path]:
    """Find all EML files in directory with case-insensitive matching.

    Searches for files matching *.eml pattern (case-insensitive) in the input
    directory. Handles Python version differences for glob() case sensitivity.

    Args:
        input_dir (Path): Directory to search for EML files.

    Returns:
        list[Path]: List of paths to EML files found.

    Note:
        Uses case_sensitive parameter for Python 3.12+, falls back to manual
        filtering for earlier versions.
    """
    # case_sensitive is added to pathlib.Path.glob() in 3.12
    # Debian is at 3.11. We can remove this test when Debian reaches 3.12.
    eml_pat = '*.eml'
    if sys.version_info.minor >= 12:
        # Nice new syntax. Unpack the Generator returned by glob() in a list.
        # Mypy won't know this syntax. Ignore it for that line.
        filepaths = list(
            input_dir.glob(  # type: ignore
                eml_pat, case_sensitive=None
            )
        )
    else:
        # Ugly old syntax
        filepaths = [
            path
            for path in input_dir.glob('**/*')
            if fnmatch.fnmatchcase(path.name.lower(), eml_pat)
        ]
    return filepaths


def _generate_attachment_list(attachments: list[_Attachment]) -> str:
    """Generate HTML table summarizing email attachments.

    Creates an HTML table with columns for attachment name, human-readable
    size, and MD5 hash for integrity verification.

    Args:
        attachments (list[_Attachment]): List of attachment metadata objects.

    Returns:
        str: HTML table string, or empty string if no attachments.

    Example Output:
        Attachments:
        Name              Size     MD5sum
        document.pdf      1.2 MB   a1b2c3d4e5f6...
        spreadsheet.xls   256 kB   f6e5d4c3b2a1...
    """
    html = ''
    if attachments:
        html += (
            '<table style="font-family: serif; '
            'margin-bottom: 20px;'
            'border-spacing: 1rem 0;'
            'text-align: left;">'
        )
        html += (
            '<thead><tr><th colspan="3">Attachments:</th></tr>'
            '<tr><th scope="col">Name</th>'
            '<th scope="col">Size</th>'
            '<th scope="col">MD5sum</th></tr></thead>'
        )
        for at in attachments:
            html += (
                f'<tr><td style="overflow-wrap: anywhere">{at.name}</td>'
                f'<td>{size(at.size)}</td>'
                f'<td>{at.md5sum}</td></tr>'
            )
        html += '</table>'

    return html


def _get_cte(message: email.message.Message) -> str:
    """Return the message part Content-Transfer-Encoding

    Args:
        message: (email.message.Message): Email message part to return the
            Content-Transer-Encoding for

    Returns (str): the email message part CTE
    """
    cte = message.get('content-transfer-encoding', '')
    return cte.cte if hasattr(cte, 'cte') else str(cte).strip().lower()


def _generate_html(
    msg: email.message.Message, logging_id: str | None = None
) -> tuple[_Header, str]:
    """Generates HTML for a given message.

    Args:
        message: (email.message.Message): Email message to generate HTML for.
        logging_id (str | None): Optional identifier for logging context.

    Returns (str): The email as HTML
    """
    email_header = _Header(msg, logging_id)
    html_content, attachments = _walk_eml(msg, logging_id)
    attachment_list = _generate_attachment_list(attachments)
    # Add UTF-8 meta tag and email header if not present
    if isinstance(html_content, str):
        html_content = f"""
<meta charset="UTF-8">
<meta http-equiv="Content-Type" content="text/html; charset=UTF-8">
{email_header.html}
{attachment_list}
<hr>
{html_content}
"""
    return email_header, html_content


def process_eml(
    eml_path: Path,
    output_path: Path,
    page: str = 'a4',
    debug_html: bool = False,
    unsafe: bool = False,
    logging_id: str | None = None,
):
    """Process a single EML file and generate a PDF.

    1. Parse EML file with email.message_from_binary_file() (fallback to
        message_from_file())
    2. Extract header (from/to/subject/date)
    3. Walk message parts to extract content and attachments
    4. Generate attachment list table
    5. Assemble complete HTML with UTF-8 meta tags, header, attachments, and
       body
    6. Generate output filename from date and subject
    7. Convert to PDF (with sanitization unless unsafe=True)

    HTML Structure:
        - UTF-8 meta tags
        - Email header table (from/to/date/subject)
        - Attachment list table
        - Horizontal rule separator
        - Email body content with embedded images

    Args:
        eml_path (Path): Path to the EML file to process.
        output_path (Path): Path where PDF will be saved. If this is a dir then
          an output filename will be derived from the email content. If this
          is a file then output_path is taken as filename.
        page (str, optional): PDF page size. Defaults to 'a4'.
        debug_html (bool, optional): Save HTML to disk for debugging.
          Defaults to False.
        unsafe (bool, optional): Skip HTML sanitization. Defaults to False.
        logging_id (str | None, optional): Identifier for logging context.
          Defaults to the eml_path name.

    Note:
        If no text content is found, the file is skipped and a warning is
        logged.
        Output filename format: {date}-{subject}.pdf
    """
    # Use filename as default logging_id if not provided
    effective_logging_id = (
        logging_id if logging_id is not None else eml_path.name
    )
    prefix = f'[{effective_logging_id}] '

    logger.info(f'{prefix}Processing {eml_path}')
    # Open and parse the .eml file
    # Try binary mode first to handle various encodings (ISO-8859-1, etc.)
    try:
        with open(eml_path, 'rb') as f:
            msg = email.message_from_binary_file(f)
    except UnicodeDecodeError:
        # Fall back to text mode for UTF-8 encoded files
        with open(eml_path, encoding='utf-8') as f:
            msg = email.message_from_file(f)

    email_header, html_content = _generate_html(msg, effective_logging_id)

    # Convert to PDF if HTML content is found
    if html_content:
        if output_path.is_dir():
            output_path = _get_output_base_path(
                email_header.date, email_header.subject, output_path
            )
        generate_pdf(
            html_content=html_content,
            outfile_path=output_path,
            debug_html=debug_html,
            page=page,
            unsafe=unsafe,
            logging_id=effective_logging_id,
        )
    else:
        logger.warning(
            f'{prefix}No plain text or HTML content found '
            f'in {eml_path}. Skipping...'
        )


def process_eml_bytes(
    contents: bytes,
    page: str = 'a4',
    debug_html: bool = False,
    unsafe: bool = False,
    logging_id: str | None = None,
) -> bytes:
    """Generates a PDF from an EML file in memory.

    Same as process_eml() but accepts and returns bytes instead of files.

    Args:
        contents (bytes): The bytes of the eml file
        page (str, optional): PDF page size. Defaults to 'a4'.
        debug_html (bool, optional): Save HTML to disk for debugging.
          Defaults to False.
        unsafe (bool, optional): Skip HTML sanitization. Defaults to False.
        logging_id (str | None, optional): Identifier for logging context.

    Returns (bytes): The bytes of a valid PDF file.
    """
    message = email.message_from_bytes(contents)
    _, html_content = _generate_html(message, logging_id)
    return generate_pdf(
        html_content=html_content,
        page=page,
        unsafe=unsafe,
        logging_id=logging_id,
    )


def process_all_emls_in_dir(
    input_dir: Path,
    output_dir: Path,
    number_of_procs: int = 1,
    debug_html: bool = False,
    page: str = 'a4',
    unsafe: bool = False,
):
    """Process all EML files in a directory to PDFs.

    Main entry point for batch processing of email files. Handles directory
    creation, file discovery, and parallel or sequential processing.

    Multiprocessing Conditions:
        Parallel processing is used when ALL of these are true:
        - number_of_procs > 1
        - logger level is not DEBUG

    Reason for Limitations:
        Debug logging outputs long messages that are not multiprocess-safe
        and would become garbled when multiple processes write simultaneously.

    Args:
        input_dir (Path): Directory containing EML files to process.
        output_dir (Path): Directory where PDFs will be saved (created if
            needed).
        number_of_procs (int): Number of parallel processes. Use 1 for
                               sequential. Defaults to 1.
        debug_html (bool): Save intermediate HTML files for debugging. Defaults
                           to False.
        page (str): PDF page size (e.g., 'a4', 'letter'). Defaults to 'a4'
        unsafe (bool): Skip HTML sanitization (use only with trusted sources).
                       Defaults to False.

    Note:
        Creates output_dir with parents if it doesn't exist.
        Exits with code 1 if output directory cannot be created.
        Uses Python's multiprocessing.Pool for parallel processing.
    """

    # Create output directory if it doesn't exist
    try:
        output_dir.mkdir(parents=True, exist_ok=True)
    except PermissionError:
        logger.error(f'Could not create output directory {output_dir}.')
        sys.exit(1)

    # Process all .eml files in input directory
    eml_file_paths = _get_filepaths(input_dir)
    # Don't use multiprocessing if n is 1 or we output debug logging.
    # We output a lot of long debug messages. That's not multiprocess safe.
    # Messages would get garbled.
    if number_of_procs == 1 or logger.level == logging.DEBUG:
        for ep in eml_file_paths:
            process_eml(ep, Path(output_dir), page, debug_html, unsafe)
    else:
        p_args = (
            (ep, Path(output_dir), page, debug_html, unsafe)
            for ep in eml_file_paths
        )
        with Pool(number_of_procs) as p:
            p.starmap(process_eml, p_args)

    print('All .eml files processed.')


def _set_log_levels():
    """Tune down Weasyprint warnings."""
    if logger.level == logging.NOTSET:
        logger.setLevel(logging.WARNING)

    wp_logger = logging.getLogger('weasyprint')
    ft_logger = logging.getLogger('fontTools')

    if logger.level == logging.DEBUG:
        quiet_loglevel = logging.WARNING
    elif logger.level in [logging.INFO, logging.WARNING]:
        quiet_loglevel = logging.ERROR
    elif logger.level == logging.ERROR:
        quiet_loglevel = logging.ERROR + 10  # This means wp will shut up!
    else:
        raise ValueError(
            f'Logger contains an unexpected level: {logger.level}'
        )

    for lgr in [wp_logger, ft_logger]:
        lgr.setLevel(quiet_loglevel)


@overload
def generate_pdf(
    *,
    html_content: str,
    outfile_path: Path,
    debug_html: bool = False,
    page: str = 'a4',
    unsafe: bool = False,
    logging_id: str | None = None,
) -> None:
    pass


@overload
def generate_pdf(
    *,
    html_content: str,
    page: str = 'a4',
    unsafe: bool = False,
    logging_id: str | None = None,
) -> bytes:
    pass


def generate_pdf(
    html_content: str,
    outfile_path: Path | None = None,
    debug_html: bool = False,
    page: str = 'a4',
    unsafe: bool = False,
    logging_id: str | None = None,
) -> bytes | None:
    """Convert HTML content to PDF with optional sanitization.

    Generates a PDF from HTML content using WeasyPrint. By default, sanitizes
    HTML to remove security and privacy risks before rendering.

    Processing Steps:
        1. Sanitize HTML (unless unsafe=True)
        2. Optionally save HTML to disk for debugging
        3. Parse HTML with WeasyPrint, which may only load data: URIs
            (unless unsafe=True)
        4. Apply page size and margins via CSS
        5. Get exclusive output file handle (prevents conflicts)
        6. Write PDF to file

    Args:
        html_content (str): The HTML content to convert to PDF.
        outfile_path (Path): Desired output file path.
        debug_html (bool, optional): If True, saves HTML to {outfile}.html for
            debugging. Defaults to False.
        page (str, optional): Page size for PDF (e.g., 'a4', 'letter').
            Defaults to 'a4'.
        unsafe (bool, optional): If True, bypasses HTML sanitization and lets
            WeasyPrint load remote and local resources. Only use when you
            completely trust the source. Defaults to False.
        logging_id (str | None, optional): Identifier for logging context.

    Note:
        HTML sanitization is performed by security.sanitize_html() unless
        unsafe=True. See security.md for details on what is filtered.

    Raises:
        Exception: Logs error if PDF generation fails, but does not re-raise.
    """
    # Build logging prefix
    prefix = f'[{logging_id}] ' if logging_id else ''

    _set_log_levels()

    if not unsafe:
        html_content = security.sanitize_html(html_content)
    try:
        if debug_html and outfile_path:
            html_file = outfile_path.parent / Path(outfile_path.name + '.html')
            with open(html_file, 'w', encoding='utf-8') as of:
                of.write(html_content)
        # Embedded images are data: URIs, so nothing else has to be loaded.
        url_fetcher = URLFetcher(
            allowed_protocols=None if unsafe else {'data'}
        )
        html = HTML(string=html_content, url_fetcher=url_fetcher)
        css = CSS(string=f'@page {{ size: {page}; margin: 1cm }}')

        if outfile_path:
            with _get_exclusive_outfile(outfile_path) as outfile:
                html.write_pdf(
                    target=outfile,
                    presentational_hints=True,
                    stylesheets=[css],
                )
            logger.info(f'{prefix}Converted to PDF successfully.')
            return None
        else:
            return html.write_pdf(
                target=None, presentational_hints=True, stylesheets=[css]
            )
    except Exception as e:
        logger.error(f'{prefix}Failed to convert: {str(e)}')
        return None


def header_to_html(header_str: str, logging_id: str | None = None) -> str:
    """Decode and HTML-escape an email header field.

    Processes encoded email headers by decoding multi-part headers and
    concatenating them into a single HTML-safe string.

    Decoding Strategy:
        1. Uses email.header.decode_header() to parse encoded headers
        2. Handles multi-part headers by concatenating them
        3. For string parts, uses them directly
        4. For byte parts, decodes with specified encoding (defaults to
            'ascii' if None)
        5. HTML-escapes the final result to prevent XSS

    Args:
        header_str (str): The raw email header string (may be RFC 2047
            encoded).
        logging_id (str | None): Optional identifier for logging context.

    Returns:
        str: Decoded and HTML-escaped header string safe for inclusion in HTML.

    Note:
        If an encoded word names an unknown charset, a warning is logged and
        that word is decoded as UTF-8 using replacement characters for invalid
        bytes. Processing continues with the remaining header parts.

    Example:
        >>> header_to_html('=?utf-8?B?SGVsbG8gV29ybGQ=?=')
        'Hello World'
        >>> header_to_html('Test <tag>')
        'Test &lt;tag&gt;'
    """
    headers = email.header.decode_header(header_str)
    headers_as_string = ''
    # decoded headers can have multiple parts. Concat them.
    for head in headers:
        # If a header contains a str, don't try to decode.
        if isinstance(head[0], str):
            headers_as_string += head[0]
        else:
            # If a header is ascii encoded then head[1] is None
            # If head[1] is not None it should be a string with the encoding.
            enc = 'ascii' if head[1] is None else head[1]
            try:
                headers_as_string += str(head[0], enc)
            except LookupError:
                # An unknown charset applies only to this encoded word.
                headers_as_string += head[0].decode('utf-8', errors='replace')
                logger.warning(
                    f'Strict decode failed for {enc} while processing '
                    f'logging_id {logging_id}. Using utf-8 with '
                    "'replace' mode as fallback."
                )

    # eml headers can contain &, <, >
    return escape(headers_as_string)
