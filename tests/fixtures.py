"""Synthetic packing slips that mirror TCGplayer's "Ship To:" layout geometry."""
import io
from reportlab.pdfgen import canvas

ORDER_A='ABCD1234-EF5678-9ABCD'
ORDER_B='WXYZ9876-QR5432-10FED'
ADDRESS=['Jane Buyer','42 Test Ave Apt 3','Springfield, IL 62701']

def slip(orders=((ORDER_A,1),),address=ADDRESS,truncate=False,layout='ship_to',lines_per_page=0):
    """orders: (order id, page count) pairs, rendered as consecutive pages."""
    stream=io.BytesIO()
    c=canvas.Canvas(stream,pagesize=(612,792))
    for oid,total in orders:
        for n in range(1,total+1):
            if n==1:
                if layout=='ship_to':
                    c.setFont('Helvetica-Bold',10); c.drawString(36,792-46,'Ship To:')
                    c.setFont('Helvetica',10)
                    for i,line in enumerate(address): c.drawString(36,792-62-i*12,line)
                    c.setFont('Helvetica-Bold',12); c.drawString(36,792-155,f'Order Number: {oid}')
                elif layout=='shipping_address':
                    c.setFont('Helvetica-Bold',10); c.drawString(36,792-160,'Shipping Address:')
                    c.setFont('Helvetica',10)
                    for i,line in enumerate(address): c.drawString(36,792-176-i*12,line)
                elif layout=='line':
                    c.setFont('Helvetica',10)
                    for i,line in enumerate(address): c.drawString(100,792-160-i*12,line)
                    c.drawString(36,792-255,'Line 1')
                else:
                    raise ValueError(f'Unknown layout: {layout}')
            c.setFont('Helvetica',10); c.drawString(42,792-316,'Quantity  Description')
            y=792-332
            for row in range(lines_per_page):
                if y<60: break
                c.setFont('Helvetica',8)
                c.drawString(42,y,f'{(row%4)+1}x  Synthetic Card #{(n-1)*lines_per_page+row+1} (Near Mint)')
                y-=11
            c.setFont('Helvetica',10)
            c.drawString(36,792-755,f'Order Number: {oid}'); c.drawString(516,792-755,f'Page {n} of {total}')
            c.showPage()
    c.save()
    data=stream.getvalue()
    return data[:-200] if truncate else data
