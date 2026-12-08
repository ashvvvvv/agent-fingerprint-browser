"""Human-only comparison sheet from actual frozen screenshot inputs."""
import argparse,json
from pathlib import Path
from PIL import Image,ImageDraw,ImageFont

HERE=Path(__file__).resolve().parent
LABELS={'adaptive_dense':'全量实心残影','adaptive_sparse':'稀疏半透明残影',
    'adaptive_outline':'原版自适应轮廓','uniform_outline':'全程等权粗轮廓',
    'max_contrast':'最大对比度叠加','segmented_dense':'四时段分别叠加',
    'sensitive_outline':'低对比度敏感轮廓','registered_outline':'特征稳像全程轮廓',
    'registered_sensitive_outline':'稳像＋低对比度敏感轮廓'}

def make_preview(case,methods,directory,extra_directory=None):
    m=json.loads((directory/'manifest.json').read_text(encoding='utf-8'))
    stimuli=[s for s in m['stimuli'] if s['case']==case]
    if extra_directory is not None:
        extra=json.loads((extra_directory/'manifest.json').read_text(encoding='utf-8'))
        stimuli += [s for s in extra['stimuli'] if s['case']==case]
    if len(methods)!=3:raise ValueError('Choose three composites plus the original')
    font_path=Path('C:/Windows/Fonts/msyh.ttc')
    font=ImageFont.truetype(str(font_path),23) if font_path.exists() else ImageFont.load_default()
    sheet=Image.new('RGB',(1600,880),'#f7f8fa');d=ImageDraw.Draw(sheet)
    panels=[('原始截图（随机选取的一帧）',stimuli[0]['image_a'])]
    panels.extend((LABELS.get(method,method),next(s['image_b'] for s in stimuli if s['method']==method)) for method in methods)
    for j,(label,path) in enumerate(panels):
        x=(j%2)*800;y=(j//2)*440
        d.text((12+x,7+y),label,font=font,fill='#213449')
        sheet.paste(Image.open(path).convert('RGB'),(x,y+40))
    dest=directory/f'{case}-comparison.png';sheet.save(dest);return dest

if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('--case',default='low_contrast-1')
    p.add_argument('--methods',nargs=3,default=['adaptive_outline','sensitive_outline','registered_outline'])
    p.add_argument('--directory',type=Path,default=HERE/'results'/'landings-stress')
    p.add_argument('--extra-directory',type=Path)
    a=p.parse_args();print(make_preview(a.case,a.methods,a.directory,a.extra_directory))
