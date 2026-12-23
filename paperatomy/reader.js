const $=id=>document.getElementById(id), q='?file='+encodeURIComponent(new URLSearchParams(location.search).get('file')),url='/api/paper-tools'+q;
$('back').href='/report'+q;
async function request(action,post=false){
 const r=await fetch(url+action,{method:post?'POST':'GET'});
 if(!r.ok)throw Error((await r.json()).error||'请求失败');
 return r.json()
}
function reader(pages){
 const root=$('pages'),num=$('num'),zoom=$('zoom');
 num.max=pages.length;$('total').textContent='/ '+pages.length;
 pages.forEach(([w,h],i)=>{
  const div=document.createElement('div');div.className='sheet';div.style.aspectRatio=w+'/'+h;
  const img=new Image();img.loading='lazy';img.alt='第 '+(i+1)+' 页';img.src=url+'&action=page&page='+(i+1);
  div.append(img);root.append(div);
 });
 function go(n){
  const page=root.children[Math.max(1,Math.min(pages.length,Math.round(n)||1))-1];
  root.scrollTop=page.offsetTop;
 }
 num.onchange=()=>go(+num.value);
 $('prev').onclick=()=>go(+num.value-1);$('next').onclick=()=>go(+num.value+1);
 zoom.onchange=()=>{const n=+num.value;root.style.setProperty('--width',zoom.value+'%');go(n)};
 root.onscroll=()=>{
  const pos=root.scrollTop+root.clientHeight*.35;
  if(document.activeElement!==num)num.value=Array.from(root.children).findIndex(p=>p.offsetTop+p.offsetHeight>pos)+1||pages.length
 };
 return h=>{
  root.querySelector('.highlight')?.remove();
  const page=root.children[h.page-1], [w,height]=pages[h.page-1], [x,y,r,b]=h.box;
  const mark=document.createElement('div');mark.className='highlight';
  Object.assign(mark.style,{left:x/w*100+'%',top:y/height*100+'%',width:(r-x)/w*100+'%',height:(b-y)/height*100+'%'});
  page.append(mark);num.value=h.page;
  root.scrollTop=page.offsetTop+mark.offsetTop-root.clientHeight*.23;
  root.scrollLeft=mark.offsetLeft+mark.offsetWidth/2-root.clientWidth/2;
 }
}
