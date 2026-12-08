"""Reuse the strict scorer for the separately frozen time-order experiment."""
import itertools
from pathlib import Path
import score_robust as scorer
scorer.OUT=Path(__file__).resolve().parent/'results'/'temporal-benchmark'
scorer.KINDS={'circle','square','triangle','diamond'}
scorer.BEHAVIORS=('clockwise','counterclockwise','steady_right','steady_left','triple_right','triple_left')+tuple('-'.join(p) for p in itertools.permutations(sorted(scorer.KINDS),3))
scorer.LIMITATIONS=[
    '六个程序生成场景，旋转、折返、图形顺序各两例，同一模型每条件一次；仅为时间信息损失的探索性压力测试。',
    '两张图均为800×400，第一张为相同随机原图；顺序拼图只有第二张内四个缩略图。预处理无LLM、不读取生成器真值。',
    '题目可能因表示方式丢失时间信息而不可判定；unknown计未识别，不等同于模型给出错误事实。',
    '每场内题目有关联，不能以逐题数宣称大样本显著性，也不能推断真实网站、任意动画或较弱模型表现。',
    '本轮专门加入时间顺序问题，不能与前一轮纯空间轨迹题混成一个通用准确率。']
if __name__=='__main__':raise SystemExit(scorer.main())
