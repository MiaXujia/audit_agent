"""Generate the plan's static architecture diagram; no application dependencies."""
from pathlib import Path
from PIL import Image, ImageDraw, ImageFont

HERE = Path(__file__).resolve().parent
FONT = Path('C:/Windows/Fonts/msyh.ttc')
BOLD = Path('C:/Windows/Fonts/msyhbd.ttc')
im = Image.new('RGB', (1800, 1300), '#F7F9FC')
d = ImageDraw.Draw(im)

def font(size, bold=False):
    return ImageFont.truetype(str(BOLD if bold else FONT), size)

def text(x, y, value, size=25, color='#334155', bold=False):
    d.text((x,y),value,font=font(size,bold),fill=color)

def box(coords, fill, outline, title, subtitle=None, title_size=27):
    d.rounded_rectangle(coords,radius=18,fill=fill,outline=outline,width=2)
    x1,y1,x2,y2=coords
    lines=[title]+([subtitle] if subtitle else [])
    heights=[title_size+9]+([27] if subtitle else [])
    top=(y1+y2-sum(heights))/2
    for index,line in enumerate(lines):
        size=title_size if index==0 else 21
        bounds=d.textbbox((0,0),line,font=font(size,index==0))
        text((x1+x2-(bounds[2]-bounds[0]))/2,top,line,size,bold=index==0)
        top+=heights[index]

def arrow(points, color='#64748B'):
    d.line(points, fill=color, width=4, joint='curve')
    (ax,ay),(bx,by)=points[-2:]
    if bx>ax:head=[(bx,by),(bx-13,by-7),(bx-13,by+7)]
    elif bx<ax:head=[(bx,by),(bx+13,by-7),(bx+13,by+7)]
    elif by>ay:head=[(bx,by),(bx-7,by-13),(bx+7,by-13)]
    else:head=[(bx,by),(bx-7,by+13),(bx+7,by+13)]
    d.polygon(head,fill=color)

text(80,45,'单体审核服务：两层容量控制',48,bold=True,color='#0F172A')
text(83,118,'单机部署  /  审核 API 1 worker  /  LiteLLM 1 worker',25,color='#64748B')

box((90,210,460,310),'#FFFFFF','#CBD5E1','外部调用方','提交工单 · 查询进度')
box((560,210,1020,310),'#FFFFFF','#CBD5E1','入口反向代理','HTTPS · 请求大小与速率限制')
box((1220,210,1700,310),'#FFF7ED','#FDBA74','模型上游','当前配置为 DeepSeek')

d.rounded_rectangle((60,370,1740,1210),radius=28,fill='#FFFFFF',outline='#CBD5E1',width=2)
text(90,384,'同一台机器',24,bold=True,color='#64748B')

d.rounded_rectangle((95,435,1110,1140),radius=23,fill='#EFF6FF',outline='#93C5FD',width=2)
text(130,461,'审核单体应用：一个业务进程',32,bold=True,color='#1D4ED8')
text(132,511,'任务管理、调度和质检逻辑一起维护与发布',22,color='#475569')

box((145,555,465,665),'#FFFFFF','#93C5FD','审核 API','提交返回任务 ID · 查询结果',25)
box((145,780,465,930),'#FFFFFF','#93C5FD','SQLite 持久化队列','等待最多 20 条 · 状态与结果',25)
box((575,555,1040,665),'#FFFFFF','#93C5FD','共享审核执行池','两个固定线程 · 全服务共用')
box((575,805,1040,940),'#DBEAFE','#60A5FA','共享 AuditRuntime','LangGraph · 每工单独立状态')
text(145,1013,'应用生命周期共用模型客户端和 MCP 会话',25,color='#1D4ED8')
text(145,1057,'不会为每个 HTTP 请求重新创建审核执行池',23,color='#475569')

d.rounded_rectangle((1180,435,1695,790),radius=23,fill='#F5F3FF',outline='#C4B5FD',width=2)
text(1210,465,'LiteLLM 模型网关',31,bold=True,color='#6D28D9')
box((1210,540,1665,650),'#FFFFFF','#C4B5FD','请求准入与短暂排队','执行 4 · 等待 8 · 最长等 15 秒',26)
box((1210,690,1665,755),'#EDE9FE','#C4B5FD','路由 · 额度保护 · 请求重试',title_size=24)

d.rounded_rectangle((1180,890,1695,1130),radius=23,fill='#ECFDF5',outline='#6EE7B7',width=2)
text(1210,915,'MCP 知识子进程',31,bold=True,color='#047857')
box((1210,980,1665,1080),'#FFFFFF','#6EE7B7','标准 stdio 工具','固定规则快照 · 预取与工具共用',26)

arrow([(460,260),(560,260)])
arrow([(790,310),(790,350),(75,350),(75,610),(145,610)],'#2563EB')
arrow([(305,665),(305,780)],'#2563EB')
text(325,703,'接收 / 查询',21,color='#2563EB')
arrow([(465,840),(520,840),(520,610),(575,610)],'#2563EB')
text(477,716,'领取',21,color='#2563EB')
arrow([(805,665),(805,805)],'#2563EB')
text(826,718,'执行审核',21,color='#2563EB')
arrow([(575,907),(465,907)],'#2563EB')
text(478,944,'结果落盘',20,color='#2563EB')
arrow([(1040,844),(1145,844),(1145,595),(1210,595)],'#7C3AED')
text(1060,802,'模型请求',20,color='#7C3AED')
arrow([(1438,650),(1438,690)],'#7C3AED')
arrow([(1438,435),(1438,310)],'#EA580C')
text(1465,340,'访问上游',21,color='#EA580C')
arrow([(1040,910),(1120,910),(1120,1030),(1210,1030)],'#059669')
text(1085,1063,'规则查询',20,color='#059669')

text(90,1231,'蓝色：控制在审工单数量     紫色：控制模型请求数量     参数为初始配置，实际能力以验收为准',23,color='#64748B')
im.save(HERE/'monolith-architecture.png')
print(HERE/'monolith-architecture.png')
