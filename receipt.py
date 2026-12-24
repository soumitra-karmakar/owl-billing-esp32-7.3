import io
from xml.sax.saxutils import escape
from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, Image, KeepTogether
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER, TA_RIGHT
import qrcode

def make_receipt(order, logo, link):
    out=io.BytesIO(); doc=SimpleDocTemplate(out,pagesize=(288,432),leftMargin=18,rightMargin=18,topMargin=15,bottomMargin=22)
    navy=colors.HexColor('#14243b'); grey=colors.HexColor('#52647a'); green=colors.HexColor('#176344'); amber=colors.HexColor('#946000')
    def p(t,size=9,color=navy,bold=False,align=0):
        return Paragraph(escape(str(t)),ParagraphStyle('x',fontName='Helvetica-Bold' if bold else 'Helvetica',fontSize=size,leading=size+3,textColor=color,alignment=align,splitLongWords=True))
    def amt(v): return 'Rs. '+format(v or 0,',.2f')
    paid=order.status=='PAID'; accent=green if paid else amber
    im=Image(logo,width=34,height=34); im.hAlign='CENTER'
    story=[im,p('OWL STORE',16,bold=True,align=TA_CENTER),p('PAYMENT RECEIPT' if paid else 'ORDER BILL',8,grey,align=TA_CENTER),Spacer(1,7)]
    card=Table([[p('PAYMENT RECEIVED' if paid else {'PENDING':'PAYMENT DUE','PAYMENT_REJECTED':'PAYMENT DUE','PAYMENT_REPORTED':'AWAITING VERIFICATION','SETTLED_FORECLOSURE':'SETTLED BY FORECLOSURE'}.get(order.status,order.status.replace('_',' ')),10,accent,True,TA_CENTER)],[p(amt(order.total),19,navy,True,TA_CENTER)]],colWidths=[252]); card.setStyle(TableStyle([('BACKGROUND',(0,0),(-1,-1),colors.HexColor('#edf5f2') if paid else colors.HexColor('#fff5df')),('TOPPADDING',(0,0),(-1,-1),2),('BOTTOMPADDING',(0,0),(-1,-1),2)])); story.extend([card,Spacer(1,7)])
    for label,value in [('Order',order.order_no),('Date',order.created_at.strftime('%d %b %Y')),('Customer',order.customer),('Mobile','******'+str(order.phone or '')[-4:]),('Reference',order.payment_ref or '-')]:
        story.append(Table([[p(label,8,grey),p(value,8)]],colWidths=[58,194],style=[('VALIGN',(0,0),(-1,-1),'TOP'),('TOPPADDING',(0,0),(-1,-1),1),('BOTTOMPADDING',(0,0),(-1,-1),1)]))
    rows=[[p('ITEM',8,bold=True),p('QTY',8,bold=True),p('AMOUNT',8,bold=True,align=TA_RIGHT)]]
    for item in order.items: rows.append([p(item.name,8),p(item.qty,8),p(amt(item.line_total),8,align=TA_RIGHT)])
    table=Table(rows,colWidths=[126,34,92],repeatRows=1); table.setStyle(TableStyle([('BACKGROUND',(0,0),(-1,0),colors.HexColor('#e8eef5')),('VALIGN',(0,0),(-1,-1),'TOP'),('LINEBELOW',(0,0),(-1,-1),.3,colors.HexColor('#dce4eb'))])); story.extend([Spacer(1,5),table,Spacer(1,5)])
    totals=[]
    for label,value in [('Subtotal',order.subtotal),('Discount',order.discount),('Tax',order.tax),('Total',order.total)]: totals.append([p(label,9,bold=label=='Total'),p(amt(value),9,bold=label=='Total',align=TA_RIGHT)])
    qr=io.BytesIO(); qrcode.make(link).save(qr,format='PNG'); qr.seek(0); qi=Image(qr,width=37,height=37); qi.hAlign='CENTER'
    story.append(KeepTogether([Table(totals,colWidths=[120,132],style=[('TOPPADDING',(0,0),(-1,-1),1),('BOTTOMPADDING',(0,0),(-1,-1),1)]),Spacer(1,4),qi,p('Scan to view your digital bill',7,grey,align=TA_CENTER),p('Thank you for choosing OWL STORE',8,navy,True,TA_CENTER)]))
    def footer(c,d): c.setFont('Helvetica',7); c.setFillColor(grey); c.drawCentredString(144,10,f'OWL STORE  |  {d.page}')
    doc.build(story,onFirstPage=footer,onLaterPages=footer); out.seek(0); return out
