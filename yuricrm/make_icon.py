"""Draw the app's icon as a Windows ICO without external image dependencies."""
from pathlib import Path
import struct
import zlib

SIZE = 256
def chunk(kind, data):
    return struct.pack('>I',len(data))+kind+data+struct.pack('>I',zlib.crc32(kind+data)&0xffffffff)

pixels=[]
for y in range(SIZE):
    line=bytearray()
    for x in range(SIZE):
        inside=24<=x<232 and 24<=y<232
        corner= (x<56 and y<56 and (x-56)**2+(y-56)**2>32**2) or (x>=200 and y<56 and (x-199)**2+(y-56)**2>32**2) or (x<56 and y>=200 and (x-56)**2+(y-199)**2>32**2) or (x>=200 and y>=200 and (x-199)**2+(y-199)**2>32**2)
        mark=(75<=x<103 and 74<=y<177) or (75<=x<178 and 149<=y<177) or (149<=x<178 and 100<=y<177)
        if mark: color=(187,237,207,255)
        elif inside and not corner: color=(20,43,49,255)
        else: color=(0,0,0,0)
        line.extend(color)
    pixels.append(b'\x00'+line)
png=b'\x89PNG\r\n\x1a\n'+chunk(b'IHDR',struct.pack('>IIBBBBB',SIZE,SIZE,8,6,0,0,0))+chunk(b'IDAT',zlib.compress(b''.join(pixels),9))+chunk(b'IEND',b'')
ico=struct.pack('<HHH',0,1,1)+struct.pack('<BBBBHHII',0,0,0,0,1,32,len(png),22)+png
Path(__file__).with_name('liniya.ico').write_bytes(ico)

