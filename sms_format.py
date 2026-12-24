import re, secrets, unicodedata
DEFAULTS={'pending':'Dear {name},\nYour OWL STORE order is ready.\nOrder No: {order}\nOrder Amount: Rs. {amount}\nPayment Status: PAYMENT DUE\nView bill and pay securely:\n{link}\nThank you for choosing OWL STORE.', 'paid':'Dear {name},\nWe have received your payment at OWL STORE.\nOrder No: {order}\nAmount Received: Rs. {amount}\nPayment Status: PAID\nView or download your receipt:\n{link}\nThank you for choosing OWL STORE.'}
# GSM default alphabet (extension characters intentionally excluded from templates).
ALPHABET='@£$¥èéùìòÇ\nØø\rÅåΔ_ΦΓΛΩΠΨΣΘΞ\x1bÆæßÉ !"#¤%&\'()*+,-./0123456789:;<=>?¡ABCDEFGHIJKLMNOPQRSTUVWXYZÄÖÑÜ§¿abcdefghijklmnopqrstuvwxyzäöñüà'
def clean_name(value):
    return re.sub(r'[^A-Za-z0-9 .-]', '', unicodedata.normalize('NFKD',str(value or '')).encode('ascii','ignore').decode())[:40].strip() or 'Customer'
def pdus(mobile, body):
    digits=mobile.lstrip('+'); assert digits.isdigit() and len(digits)<=15
    if any(c not in ALPHABET or c=='\x1b' for c in body): raise ValueError('Use GSM basic alphabet only')
    chunks=[body] if len(body)<=160 else [body[i:i+153] for i in range(0,len(body),153)]
    if len(chunks)>4: raise ValueError('Maximum four SMS segments')
    ref=secrets.randbelow(256); result=[]
    padded=digits+('F' if len(digits)%2 else ''); addr=''.join(padded[i:i+2][::-1] for i in range(0,len(padded),2))
    for i,chunk in enumerate(chunks):
        multi=len(chunks)>1; header=bytes([5,0,3,ref,len(chunks),i+1]) if multi else b''
        offset=49 if multi else 0; udl=len(chunk)+(7 if multi else 0)
        data=int.from_bytes(header,'little')
        for j,c in enumerate(chunk): data |= ALPHABET.index(c) << (offset+7*j)
        ud=data.to_bytes((udl*7+7)//8,'little').hex().upper()
        pdu='00'+('41' if multi else '01')+'00'+f'{len(digits):02X}'+('91' if mobile.startswith('+') else '81')+addr+'0000'+f'{udl:02X}'+ud
        result.append({'pdu':pdu,'length':len(pdu)//2-1})
    return result
