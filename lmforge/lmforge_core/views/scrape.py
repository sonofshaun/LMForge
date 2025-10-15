import re
from ..utils.content_cleaner import clean_html_anysite, clean_plaintext_anysite
import logging
from ..utils.bs4_cleaner import clean_html_bytes

logger = logging.getLogger(__name__)
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework import status
import requests
import json
from bs4 import BeautifulSoup
from django.shortcuts import render
from openpyxl import load_workbook
from io import BytesIO
from ..models.scraped_data import ScrapedData  # Import the model to save data
import pdfplumber
import markdown
from transformers import pipeline

from django.conf import settings
from django.conf.urls.static import static

def _final_text_pass(body: str) -> str:
    if not body:
        return body

    # ---------- helpers ----------
    def collapse_ws(s: str) -> str:
        s = re.sub(r"[ \t]+", " ", s)
        s = re.sub(r"\n{3,}", "\n\n", s)
        return s.strip()

    def is_heading(line: str) -> bool:
        L = line.strip()
        if not L:
            return False
        # Short + Title Case or ALL CAPS → likely heading
        return (len(L) <= 90) and (L == L.title() or L.isupper())

    def is_real_para(line: str) -> bool:
        s = line.strip()
        return len(s) >= 120 or len(s.split()) >= 20

    def is_authorish(line: str) -> bool:
        low = line.lower()
        return any(x in low for x in ["author", "authors", "staff", "editor", "by ", "updated", "published"])

    # ---------- 0) normalize ----------
    body = collapse_ws(body)
    lines = [l.strip() for l in body.split("\n")]

    # ---------- 1) trim top boilerplate to first real heading/paragraph ----------
    out = []
    started = False
    for ln in lines:
        if not ln:
            continue
        if not started:
            if is_authorish(ln) or ln.lower() in {"ibm think", "share", "link copied", "subscribe today"}:
                continue
            # start when we hit a heading-ish line or a real paragraph
            if is_heading(ln) or is_real_para(ln) or len(ln.split()) >= 5:
                started = True
                out.append(ln)
            else:
                continue
        else:
            out.append(ln)
    lines = out

    # ---------- 2) remove MID-PAGE promo blocks only (don’t cut rest) ----------
    MIDPAGE_MARKERS = [
        "the latest ai news", "mixture of experts", "subscribe today",
        "watch all episodes", "explore the series"
    ]
    cleaned = []
    skipping = False
    for ln in lines:
        low = ln.lower()
        if not skipping and any(m in low for m in MIDPAGE_MARKERS):
            skipping = True
            continue
        if skipping:
            # stop skipping at next heading-like line (new section)
            if is_heading(ln):
                skipping = False
                cleaned.append(ln)
            continue
        cleaned.append(ln)
    lines = cleaned

    # ---------- 3) cut TAIL rails from first tail marker to end ----------
    TAIL_MARKERS = [
        "related", "related content", "related solutions", "resources",
        "report", "training", "video", "ebook", "guide", "footnotes",
        "take the next step", "further reading", "you may also like",
        "sponsored", "explore watsonx.ai", "explore ai solutions"
    ]
    tail_idx = None
    for i, ln in enumerate(lines):
        low = ln.lower()
        if any(m in low for m in TAIL_MARKERS):
            # only treat it as tail if it happens after the first quarter of the text
            if i > max(3, int(len(lines) * 0.25)):
                tail_idx = i
                break
    if tail_idx is not None:
        lines = lines[:tail_idx]

    # ---------- 4) REBUILD PARAGRAPHS (fix split one-word lines) ----------
    # group into blocks separated by blank lines; join internal lines with spaces
    blocks = []
    cur = []
    for ln in lines:
        if not ln.strip():
            if cur:
                blocks.append(cur); cur = []
        else:
            cur.append(ln)
    if cur:
        blocks.append(cur)

    rebuilt = []
    for blk in blocks:
        # if mostly bullets, keep one item per line
        bullet_like = sum(1 for l in blk if l.lstrip().startswith(("- ", "• "))) >= max(1, int(0.6 * len(blk)))
        if bullet_like:
            # normalize bullets to "- " and keep
            for l in blk:
                L = l.lstrip()
                rebuilt.append(L if L.startswith(("- ", "• ")) else f"- {L}")
            rebuilt.append("")
            continue

        # if single-line heading block, keep as its own block
        if len(blk) == 1 and is_heading(blk[0]):
            rebuilt.append(blk[0]); rebuilt.append(""); continue

        # otherwise, join lines into one paragraph
        para = " ".join(blk)
        # fix stray commas/spacing caused by line breaks
        para = re.sub(r"\s+,", ",", para)
        para = re.sub(r",\s+", ", ", para)
        rebuilt.append(para)
        rebuilt.append("")

    body = "\n".join(rebuilt).strip()

    # ---------- 5) remove duplicate consecutive headings & collapse whitespace ----------
    final_lines = []
    for ln in body.split("\n"):
        if final_lines and is_heading(ln) and final_lines[-1].lower() == ln.lower():
            continue
        final_lines.append(ln.strip())

    body = collapse_ws("\n".join(final_lines))
    return body

class ScrapeDataView(APIView):
    def get(self, request):
        url = request.GET.get('url')
        title = request.GET.get('title')
        print(title)
        if not url:
            return Response({'error': 'Please provide a URL.'}, status=status.HTTP_400_BAD_REQUEST)

        try:
            # Fetch the data from the URL
            response = requests.get(url)
            response.raise_for_status()  # Raise an error for bad status codes
        except requests.RequestException as e:
            return Response({'error': f'Failed to retrieve data from the URL. Error: {str(e)}'}, status=status.HTTP_400_BAD_REQUEST)

        # Detect the content type
        content_type = response.headers.get('Content-Type', '').lower()

        # Initialize variables for content storage
        scraped_content = None
        binary_content = None
        file_type = None

        if 'application/json' in content_type:
            file_type = 'json'
            scraped_content = json.dumps(response.json(), indent=4)  # Convert JSON to string

        elif 'application/xml' in content_type or 'text/xml' in content_type:
            file_type = 'xml'
            scraped_content = response.content.decode('utf-8')  # Decode XML content

        elif 'text/plain' in content_type:
            file_type = 'text'
            scraped_content = response.content.decode('utf-8')  # Decode plain text content

        elif 'text/html' in content_type:
            # Use a browsery UA to avoid bot/alt pages
            headers = {
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
                )
            }
            try:
                # Re-fetch once with headers (safer for enterprise sites)
                response = requests.get(url, headers=headers, timeout=30)
            except Exception as e:
                logger.exception("Refetch with headers failed")
                return Response({'error': f'HTTP fetch failed: {str(e)}'}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

            # Keep file_type as 'html' to match your previous behavior in the UI
            file_type = 'html'

            try:
                # Use the universal cleaner
                cleaned = clean_html_bytes(response.content, url)
                scraped_content = cleaned["body"].strip()
                scraped_content = re.sub(r"\n{3,}", "\n\n", scraped_content)
                scraped_content = _final_text_pass(scraped_content)


                # Title precedence: user input > page title > fallback
                page_title = (cleaned.get("title") or "").strip()
                user_title = (request.data.get("title") or "").strip()
                title = user_title or page_title or "Scraped Page"

                # Keep original HTML as bytes (optional but nice to have)
                raw_html_bytes = response.content
                # Fallback: if no body text was found, try the plaintext cleaner
                if not scraped_content:
                    scraped_content = clean_plaintext_anysite(response.text)


            except Exception as e:
                # Never 500 because of the cleaner — fall back to basic soup
                logger.exception("Cleaner failed; falling back to simple soup: %s", e)
                soup = BeautifulSoup(response.content, 'html.parser')
                for t in soup(["script","style","meta","noscript"]):
                    t.extract()
                scraped_content = re.sub(r"\n{3,}", "\n\n", soup.get_text("\n", strip=True))
                scraped_content = _final_text_pass(scraped_content)
                user_title = (request.data.get("title") or "").strip()
                title = user_title or (soup.title.get_text(" ", strip=True) if soup.title else "Scraped Page")
                raw_html_bytes = response.content



        elif 'text/csv' in content_type or 'application/csv' in content_type:
            file_type = 'csv'
            scraped_content = response.content.decode('utf-8')  # Decode CSV content

        elif 'application/vnd.ms-excel' in content_type or 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet' in content_type:
            file_type = 'xlsx'

            # For xlsx, we store the binary content
            try:
                binary_content = response.content  # Store the binary content as is
            except Exception as e:
                return Response({'error': f'Error processing xlsx file: {str(e)}'}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

        else:
            return Response({'error': f'Unsupported content type: {content_type}'}, status=status.HTTP_400_BAD_REQUEST)

        # Save the scraped data to the database
        scraped_data = ScrapedData.objects.create(
            url=url,
            file_type=file_type,          # 'html'
            content=scraped_content,      # CLEAN TEXT goes here
            binary_content=raw_html_bytes, # ORIGINAL HTML here (optional but recommended)
            pdf_file=None,
            title=title                   # USER TITLE wins
        )

        # return Response({'success': f'Successfully saved data from {url} to the database.'}, status=status.HTTP_200_OK)
    
        # Fetch the latest scraped data after saving
        latest_scraped_data = ScrapedData.objects.latest('created_at')

        # API response after saving the data
        return Response({
            'success': f'Successfully saved data from {url} to the database.',
            'url': latest_scraped_data.url,
            'file_type': latest_scraped_data.file_type,
            'content': latest_scraped_data.content
        }, status=status.HTTP_200_OK)

class UploadPDFView(APIView):
    def post(self, request):
        pdf_file = request.FILES.get('pdf_file')
        output_format = request.POST.get('output_format')
        title = request.POST.get('title')

        if not pdf_file or not output_format:
            return Response({'error': 'PDF file and output format are required.'}, status=status.HTTP_400_BAD_REQUEST)

        try:
            # Extract text from PDF using pdfplumber
            extracted_text = ""
            with pdfplumber.open(pdf_file) as pdf:
                for page in pdf.pages:
                    extracted_text += page.extract_text() + "\n\n"

            # Convert the extracted text to HTML or JSON
            file_type = ''
            converted_content = ''

            if output_format == 'html':
                # Convert extracted text to HTML
                converted_content = markdown.markdown(extracted_text)
                file_type = 'html'

            elif output_format == 'json':
                # Convert extracted text to JSON (as an array of lines)
                json_content = {"content": extracted_text.strip().split('\n')}
                converted_content = json_content
                file_type = 'json'

            elif output_format == 'text':
                converted_content = extracted_text.strip()
                file_type = 'text'

            else:
                return Response({'error': 'Unsupported output format.'}, status=status.HTTP_400_BAD_REQUEST)

            # Save the converted HTML or JSON to the database
            scraped_data = ScrapedData.objects.create(
                file_type=file_type,
                content=converted_content if file_type == 'html' else str(converted_content),
                title = title
                # pdf_file=pdf_file  
            )

            # Fetch the latest scraped data after saving
            latest_scraped_data = ScrapedData.objects.latest('created_at')

            return Response({
                'success': f'PDF successfully converted to {output_format.upper()}.',
                'file_type': file_type,
                'content': converted_content,
                'latest_scraped_data': {
                    'url': latest_scraped_data.url,
                    'file_type': latest_scraped_data.file_type,
                    'content': latest_scraped_data.content,
                    # 'pdf_file_url': latest_scraped_data.pdf_file.url if latest_scraped_data.pdf_file else None  
                }
            }, status=status.HTTP_200_OK)

        except Exception as e:
            return Response({'error': f'Error processing PDF: {str(e)}'}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)
        
# Template view to render the latest scraped data
def scrape_view(request):
    # Fetch the most recent scraped data
    try:
        latest_scraped_data = ScrapedData.objects.latest('created_at')  # Get the latest entry
    except ScrapedData.DoesNotExist:
        latest_scraped_data = None  # Handle case if no data exists

    # Pass the latest data to the template
    return render(request, 'scrape.html', {'latest_scraped_data': latest_scraped_data})

class SaveManualTextView(APIView):
    def post(self, request):
        text = request.data.get('text')
        title = request.data.get('title')
        if not text:
            return Response({'error': 'Please provide text.'}, status=status.HTTP_400_BAD_REQUEST)

        # Save the manually entered text to the database
        scraped_data = ScrapedData.objects.create(
            file_type='text',
            content=text,
            title=title
        )

        # Fetch the latest scraped data after saving
        latest_scraped_data = ScrapedData.objects.latest('created_at')

        return Response({
            'success': 'Successfully saved manually entered text.',
            'file_type': latest_scraped_data.file_type,
            'content': latest_scraped_data.content
        }, status=status.HTTP_200_OK)
