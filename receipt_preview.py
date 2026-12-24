import base64
import io
import pypdfium2 as pdfium
from threading import Lock
# PDFium is not thread-safe, even across independent documents.
_render_lock = Lock()

def preview_pages(output):
    images=[]
    with _render_lock:
        doc=pdfium.PdfDocument(output.getvalue())
        try:
            for i in range(len(doc)):
                page=doc[i]
                try:
                    bitmap=page.render(scale=3)
                    try:
                        buf=io.BytesIO()
                        bitmap.to_pil().save(buf,format='PNG')
                        images.append(base64.b64encode(buf.getvalue()).decode('ascii'))
                    finally: bitmap.close()
                finally: page.close()
        finally: doc.close()
    return images
