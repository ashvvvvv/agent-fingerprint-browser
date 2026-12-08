// Procedural drawing and truth share a path definition, never a vision model.
const cvs=document.querySelector('canvas');const g=cvs.getContext('2d');
window.Bench={};
Bench.ellipse=(x,y,rx,ry,color,a=0)=>{g.fillStyle=color;g.beginPath();g.ellipse(x,y,rx,ry,a,0,Math.PI*2);g.fill()};
Bench.poly=(pts,color)=>{g.fillStyle=color;g.beginPath();pts.forEach(([x,y],i)=>i?g.lineTo(x,y):g.moveTo(x,y));g.closePath();g.fill()};
Bench.animal=(kind,x,y,color,scale=1)=>{
  const e=Bench.ellipse,p=Bench.poly;g.save();g.translate(x,y);g.scale(scale,scale);
  if(kind==='rabbit'){e(0,0,17,12,color);e(11,-12,11,11,color);e(7,-29,4,13,color,-.15);e(18,-29,4,13,color,.15);e(-17,0,5,5,'#fff');e(15,-14,2,2,'#172a3c')}
  if(kind==='cat'){e(0,0,18,12,color);e(12,-14,12,11,color);p([[2,-20],[3,-33],[12,-24]],color);p([[14,-24],[24,-32],[23,-16]],color);g.strokeStyle=color;g.lineWidth=7;g.lineCap='round';g.beginPath();g.moveTo(-15,0);g.quadraticCurveTo(-33,-23,-23,-25);g.stroke();e(10,-15,1.8,2,'#172a3c');e(19,-15,1.8,2,'#172a3c')}
  if(kind==='bird'){e(0,0,19,13,color);e(13,-12,11,11,color);p([[22,-14],[34,-9],[23,-6]],'#e8ad26');p([[-14,-3],[-31,-14],[-25,4]],color);e(-3,0,11,6,'#f6e2c9',-.15);e(16,-14,2,2,'#172a3c');g.strokeStyle='#b58024';g.lineWidth=2;g.beginPath();g.moveTo(-5,10);g.lineTo(-5,18);g.moveTo(7,10);g.lineTo(7,18);g.stroke()}
  if(kind==='turtle'){e(-12,10,6,5,color);e(12,10,6,5,color);e(23,1,9,8,color);e(0,0,22,15,color);g.strokeStyle='#eff5de';g.lineWidth=2;g.beginPath();g.ellipse(0,0,12,9,0,0,Math.PI*2);g.moveTo(-20,0);g.lineTo(20,0);g.moveTo(0,-14);g.lineTo(0,14);g.stroke();e(27,-1,1.8,1.8,'#172a3c')}
  g.restore();
};
Bench.position=(o,j,i,shared=false)=>{
  let p=i/15;if(o.reverse)p=1-p;
  const ox=shared?0:(j%2)*400,oy=shared?0:Math.floor(j/2)*200;
  const cx=shared?400:200,cy=shared?205:116,dx=shared?285:123,dy=shared?104:39;
  let x=cx,y=cy;
  if(o.behavior==='horizontal'){x=cx-dx+2*dx*p;y=cy}
  if(o.behavior==='vertical'){x=cx;y=cy-dy+2*dy*p}
  if(o.behavior==='jump'){x=cx-dx+2*dx*p;y=cy+dy-1.9*dy*Math.sin(Math.PI*p)}
  if(o.behavior==='orbit'){const a=p*Math.PI*2+o.phase;x=cx+dx*.77*Math.cos(a);y=cy+dy*Math.sin(a)}
  if(shared&&o.behavior==='stationary'){x=665;y=64}
  if(shared&&o.behavior==='flashing'){x=130;y=70}
  return [x+ox,y+oy];
};
Bench.actors=(cfg,i,options={})=>{cfg.objects.forEach((o,j)=>{if(o.behavior==='flashing'&&!o.visible_frames.includes(i))return;const [x,y]=Bench.position(o,j,i,options.shared||false);Bench.animal(o.kind,x,y,o.hex,cfg.scale||1)})};
// Fixed unobstructed scenery counter used identically across families.
Bench.stars=(cfg)=>{for(let k=0;k<cfg.star_count;k++){const x=30+k*33,y=380;let pts=[];for(let a=0;a<10;a++){const t=a*Math.PI/5-Math.PI/2,r=a%2?3:7;pts.push([x+Math.cos(t)*r,y+Math.sin(t)*r])}Bench.poly(pts,'#e3ad24')}};
