"""Summarize three complete frozen local studies without mixing denominators."""
import json
from collections import defaultdict
from pathlib import Path

HERE=Path(__file__).resolve().parent
ROUNDS=[('第一轮：常规场景','landings-benchmark'),('第二轮：新种子复测','landings-validation'),('第三轮：压力场景','landings-stress')]

def fraction(r):return str(r['correct'])+'/'+str(r['total'])

def write_report():
    studies=[]
    for label,name in ROUNDS:
        directory=HERE/'results'/name
        scores=json.loads((directory/'scores.json').read_text(encoding='utf-8'))
        manifest=json.loads((directory/'manifest.json').read_text(encoding='utf-8'))
        if scores['status']!='FINAL' or scores['completed_samples']!=scores['expected_samples']:
            raise ValueError('All three studies must be complete')
        studies.append((label,name,scores,manifest))
    repeats_path=HERE/'results'/'landings-repeats'/'scores.json'
    hybrid_path=HERE/'results'/'landings-hybrid'/'scores.json'
    repeats=json.loads(repeats_path.read_text(encoding='utf-8')) if repeats_path.exists() else None
    hybrid=json.loads(hybrid_path.read_text(encoding='utf-8')) if hybrid_path.exists() else None
    if repeats is not None and repeats['status']!='FINAL':raise ValueError('Repeats incomplete')
    if hybrid is not None and hybrid['status']!='FINAL':raise ValueError('Hybrid incomplete')
    total=sum(s['completed_samples'] for _,_,s,_ in studies)+(repeats['completed_samples'] if repeats else 0)+(hybrid['independent_judgments'] if hybrid else 0)
    scene_count=sum(s['scene_count'] for _,_,s,_ in studies)
    lines=['# 本地动态图像压缩：盲测与重复验证','',
        f'完成 {total} 组独立两图作答，底层场景 {scene_count} 个。所有图片来自本地自建动画的浏览器真实截图。',
        '截图、随机选帧、背景估计、叠加和稳像均由程序完成，不调用视觉模型；模型只负责盲测作答。',
        '每组固定两张 800×400 图片：同场景各方案共用同一张随机原始截图，加一张合成图。',
        '每组新建无历史子代理，继承同一模型，使用 medium 推理；只提供两张图片及方法说明，不提供源码或答案。',
        '所有候选输入在对应轮次盲测前冻结，保存原始回答，检查唯一任务标识和图片哈希。',
        '', '## 问题与口径','',
        '- 跳得最高：比较脚到岛面基准的最大离地高度；不比较头顶，也不只看最后一帧。',
        '- 未落过的岛：要求完整集合一致。脚接触岛面才算，飞越不算；包含片段首尾，忽略片段外事件。',
        '- unknown 计未识别，并计入全部计划场景分母。逐岛指标只作补充，不稀释集合题的错误。',
        '- 每段包含 16 个受控时刻、间隔 100ms 的截图；这不是实测截图 FPS，也不能保证捕捉任意更短事件。',
        '']
    for label,name,scores,manifest in studies:
        lines += ['## '+label,'',f"场景 {scores['scene_count']} 个；独立作答 {scores['completed_samples']} 组。",'',
            '| 方案 | 跳高正确 | 未落岛集合全对 | 两题全对 |', '|---|---:|---:|---:|']
        for method in scores['methods']:
            c=method['counts'];lines.append('| '+method['label']+' | '+fraction(c['highest_animal_exact'])+' | '+fraction(c['unvisited_set_exact'])+' | '+fraction(c['both_exact'])+' |')
        duplicate_cases=0
        for case in manifest['cases']:
            relevant=[s for s in manifest['stimuli'] if s['case']==case['id']]
            groups=defaultdict(list)
            for s in relevant:groups[s['hashes']['b.png']].append(s['method'])
            if any(len(v)>1 for v in groups.values()):duplicate_cases+=1
        lines += ['',f'该轮 {duplicate_cases} 个场景存在不同方法输出相同合成图的情况；方法说明可能不同。一次作答差异不能证明算法差异。',
            f'完整逐场记录、unknown、集合 P/R/F1、处理耗时见 results/{name}/REPORT.md。','']
    stress=studies[-1][2]
    best=max(m['counts']['both_exact']['correct'] for m in stress['methods'])
    leaders=[m for m in stress['methods'] if m['counts']['both_exact']['correct']==best]
    lines += ['## 压力集首次作答的最高一档','',
        '按“两题同时全对”的场景数并列，不为并列项虚构先后：'+ '、'.join(m['label'] for m in leaders)+'。',
        '不同方案参与轮数不同，不能把第一轮 8 个场景与第三轮 6 个场景的分数直接排序，也不把方法未参加的轮次补为零。','']
    ranking=[]
    if repeats is not None:
        ranking=[dict(method=m['method'],label=m['label'],counts=m['combined']['counts']) for m in repeats['methods']]
        if hybrid is not None:ranking.append(dict(method=hybrid['method'],label=hybrid['label'],counts=hybrid['aggregate']['counts']))
        ranking.sort(key=lambda m:-m['counts']['both_exact']['correct'])
        lines += ['## 最终重复验证：同6场景，每条件3次','',
            '复测继续使用同6个压力场景，重复不会增加场景多样性。下表每种方法的分母均为18次独立作答。',
            '前5种方法含首次响应及两次追加响应；组合方法单独进行三次新响应。候选选择和组合开发均发生在看到压力集结果后，属于探索性比较。','',
            '| 方案 | 跳高正确 | 未落岛集合全对 | 两题全对 | 全对率 |','|---|---:|---:|---:|---:|']
        for row in ranking:
            c=row['counts'];lines.append('| '+row['label']+' | '+fraction(c['highest_animal_exact'])+' | '+fraction(c['unvisited_set_exact'])+' | '+fraction(c['both_exact'])+f" | {c['both_exact']['percent']:.1f}% |")
        lines += ['',
            '组合方法先做逐帧特征稳像，再做低对比度敏感轮廓。浅色物体的轮廓与镜头移动分开处理，均只使用截图像素。',
            '组合方法本次18/18不等于总体100%；它没有在新的未知场景或其他模型上验证，不能把这张表解释成通用通过率。',
            '完整新增/12与合并/18、逐场景/3记录：results/landings-repeats/REPORT.md；组合记录：results/landings-hybrid/REPORT.md。','']
    lines += ['## 迭代内容','',
        '- 全程等权粗轮廓：每个采样时刻都保留较清晰轮廓，不让最后一帧的实心动物遮掉旧证据。',
        '- 最大对比度：每个变化像素选择与估计背景差别最大的真实观测颜色，减少后帧覆盖。',
        '- 四时段分别叠加：将全部 16 帧分四段，各段叠加后拼成一张图，减少单幅重叠。',
        '- 低对比度敏感轮廓：根据安静像素的变化量降低前景阈值，保留较浅的物体轮廓。',
        '- 特征稳像：逐对相邻截图跟踪特征、累积相机平移，避免重复岛屿的整周期误配；缺失边缘用真实参考像素填充，消除黑边和镜像假岛。',
        '', '## 重要限制','',
        '- 这些题型是常见例子，并非完整清单；其他任务可能需要时间顺序、次数或方向，而无时间编码的残影会丢失这些信息。',
        '- 数据为同一程序风格的少量合成动画，仍有明显领域局限。前两轮及压力初测每条件一次，复测部分每条件三次；分数没有统计显著性保证。',
        '- 相同输入也会有作答波动，不能把一场差距解释成稳定优势；新方案并未在所有旧轮次重测。',
        '- 结果不是外部网站的验证通过率，不能保证较弱视觉模型或未知动画的表现。',
        '- PNG 字节数不是图像 token。实验没有获取真实 API token 用量，不据文件大小推算节省比例。',
        '', '## 可复用入口','',
        'compress_clip.py 接收现成 PNG 截图序列，只输出 reference.png、composite.png 和记录文件。',
        '当前实验实现要求每帧 800×400；四格/八格/四时段布局固定 16 帧，其他核心叠加方案可接收更多帧。',
        '本地实验入口默认使用组合方法；这没有修改浏览器服务端、MCP或其他生产流程。',
        '示例：python tools/interaction-sandbox/compress_clip.py <截图目录> --output-dir <输出目录> --method registered_sensitive_outline',
        '']
    dest=HERE/'MOTION-RESULTS.md';dest.write_text('\n'.join(lines),encoding='utf-8')
    print(json.dumps(dict(report=str(dest),independent_judgments=total,scenes=scene_count,
                         highest_tier=[m['method'] for m in leaders],
                         repeated_ranking=[dict(method=r['method'],both=r['counts']['both_exact']) for r in ranking]),ensure_ascii=True))

if __name__=='__main__':write_report()
