"""Human-only gallery of real browser screenshots, never sent to model judges."""
import json
from pathlib import Path
from PIL import Image,ImageDraw,ImageFont
P=Path(__file__).resolve().parent/'results'/'robust-benchmark'
m=json.loads((P/'manifest.json').read_text())
families={'neon':'深色霓虹','occlusion':'前景遮挡','camera':'镜头平移','crossing':'交叉运动','particles':'动态背景'}
font=ImageFont.truetype('C:/Windows/Fonts/msyh.ttc',19)
grid=Image.new('RGB',(1600,1290),'#e3ebf1');d=ImageDraw.Draw(grid)
panels=[]
for family,label in families.items():
    s=next(s for s in m['stimuli'] if s['family']==family and s['case'].endswith('-1') and s['method']=='endpoints')
    panels.append((label+'：随机原始截图',s['image_a']))
s=next(s for s in m['stimuli'] if s['case']=='neon-1' and s['method']=='adaptive_outline')
panels.append(('同一霓虹场景：自适应轮廓合成',s['image_b']))
for i,(label,path) in enumerate(panels):
    x,y=(i%2)*800,(i//2)*430
    d.text((x+12,y+3),label,font=font,fill='#183047')
    grid.paste(Image.open(path),(x,y+29))
grid.save(P/'animation-families.png')
print(str((P/'animation-families.png').resolve()))
