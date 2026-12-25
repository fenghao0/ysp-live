// 将央视频网页版加扰 TS 片段转成干净 TS：视频 NAL 用 wasm 解密后重新封装
function splitNals(es){
  const starts=[]; let i=0;
  while(i<es.length-3){
    if(es[i]===0&&es[i+1]===0&&es[i+2]===1){ starts.push([i,3]); i+=3; }
    else if(es[i]===0&&es[i+1]===0&&es[i+2]===0&&es[i+3]===1){ starts.push([i,4]); i+=4; }
    else i++;
  }
  const nals=[];
  for(let k=0;k<starts.length;k++){
    const [s,sc]=starts[k];
    const e=(k+1<starts.length)?starts[k+1][0]:es.length;
    nals.push(es.subarray(s+sc,e));
  }
  return nals;
}
function escapeNal(nal){
  const out=[]; let zeros=0;
  for(let i=0;i<nal.length;i++){
    const b=nal[i];
    if(zeros>=2 && b<=3){ out.push(3); zeros=0; }
    out.push(b);
    if(b===0) zeros++; else zeros=0;
  }
  return Buffer.from(out);
}
function findPids(buf){
  let pmtPid=null, videoPid=null, audioPid=null;
  for(let off=0; off+188<=buf.length; off+=188){
    if(buf[off]!==0x47) continue;
    const pid=((buf[off+1]&0x1f)<<8)|buf[off+2];
    const pusi=(buf[off+1]>>6)&1;
    if(pid===0 && pusi){
      let p=off+4; p+=1+buf[p];
      const secLen=((buf[p+1]&0x0f)<<8)|buf[p+2];
      let q=p+8; const end=p+3+secLen-4;
      while(q+4<=end){ const prog=(buf[q]<<8)|buf[q+1]; const mpid=((buf[q+2]&0x1f)<<8)|buf[q+3]; if(prog!==0) pmtPid=mpid; q+=4; }
    }
  }
  if(pmtPid===null) return {pmtPid,videoPid,audioPid};
  for(let off=0; off+188<=buf.length; off+=188){
    if(buf[off]!==0x47) continue;
    const pid=((buf[off+1]&0x1f)<<8)|buf[off+2];
    const pusi=(buf[off+1]>>6)&1;
    if(pid===pmtPid && pusi){
      let p=off+4; p+=1+buf[p];
      const secLen=((buf[p+1]&0x0f)<<8)|buf[p+2];
      let q=p+12; const end=p+3+secLen-4;
      while(q+5<=end){
        const st=buf[q]; const ep=((buf[q+1]&0x1f)<<8)|buf[q+2]; const esLen=((buf[q+3]&0x0f)<<8)|buf[q+4];
        if(st===0x1b) videoPid=ep;
        else if(st===0x0f||st===0x03||st===0x04) audioPid=ep;
        q+=5+esLen;
      }
      break;
    }
  }
  return {pmtPid,videoPid,audioPid};
}
function encTs(v, prefix){
  const hi=Math.floor(v/4294967296)&0x07;
  const lo=v>>>0;
  return [ ((prefix&0x0f)<<4) | (hi<<1) | 0x01, (lo>>>22)&0xff, ((lo>>>14)&0xfe)|1, (lo>>>7)&0xff, ((lo<<1)&0xfe)|1 ];
}
function buildPes(es, pts, dts, hasDts, streamId, flags1){
  const hlen = 5 + (hasDts?5:0);
  const payloadLen = es.length + 3 + hlen;
  const plen = payloadLen<=0xffff ? payloadLen : 0;
  const head=[0,0,1, streamId||0xe0, (plen>>8)&0xff, plen&0xff, flags1===undefined?0xc0:flags1, (hasDts?0xc0:0x80), hlen];
  head.push(...encTs(pts, 3));
  if(hasDts) head.push(...encTs(dts, 1));
  return Buffer.concat([Buffer.from(head), es]);
}
function packetize(pes, pid, ccStart, pcrBytes){
  const packets=[]; let cc=ccStart; let pos=0; let first=true;
  while(pos<pes.length){
    const pkt=Buffer.alloc(188);
    pkt[0]=0x47;
    pkt[1]=(first?0x40:0x00)|((pid>>8)&0x1f);
    pkt[2]=pid&0xff;
    const remain=pes.length-pos;
    if(first && pcrBytes){
      // adaptation field: len=7, flags=0x10, PCR 6 bytes
      pkt[3]=0x30|cc; pkt[4]=7; pkt[5]=0x10; pcrBytes.copy(pkt,6);
      const take=Math.min(remain,184-8);
      pkt.set(pes.subarray(pos,pos+take),12);
      pos+=take;
    } else if(remain>=184){
      pkt[3]=0x10|cc; pkt.set(pes.subarray(pos,pos+184),4); pos+=184;
    } else {
      const stuff=184-remain;
      pkt[3]=0x30|cc;
      if(stuff===1){ pkt[4]=0; }
      else { pkt[4]=stuff-1; pkt[5]=0x00; for(let k=1;k<stuff-1;k++) pkt[5+k]=0xff; }
      pkt.set(pes.subarray(pos),4+stuff); pos+=remain;
    }
    packets.push(pkt); cc=(cc+1)&0x0f; first=false;
  }
  return {packets, cc};
}
// 解密一个 PES 的 ES，返回新 ES
// 与浏览器 hls.cmg.js 对齐：isLiveDecode 由 SPS 的 byte2 低两位决定
//   (sps[2]&3)===1 || ===2 → 直播加密流，type1/type5 NAL 才调 moduleDecData 解密；
//   否则（如四川卫视 scws、CETV-1 的 SPS byte2=0x00）流本身是明文，不能再解密，否则会改坏明文。
function decryptEs(es, dec, opts){
  const nals=splitNals(es);
  const state=(opts&&opts.liveState)||{isLive:false};
  const parts=[];
  for(const nal of nals){
    if(!nal.length) continue;
    const t=nal[0]&0x1f;
    if(dec.update) dec.update();
    if(t===7){
      // SPS：先按 byte2 低两位判定直播加密标记（一旦为真不再重置，与浏览器短路逻辑一致），
      // 再走一次 moduleDecData（结果丢弃，用于推进 wasm 状态），最后 byte2 清零（浏览器同样清零）
      if(!state.isLive){ const f=nal.length>2?(nal[2]&0x03):0; state.isLive=(f===1||f===2); }
      dec.decrypt(nal);
      const n=Buffer.from(nal);
      if(n.length>2) n[2]=0;
      parts.push(Buffer.from([0,0,0,1]), n);
    } else if(t===1||t===5){
      if(state.isLive){
        // 加密 NAL：wasm 输出已是带防竞争字节的 Annex-B NAL（与原输入同为转义形式），直接使用，不可再转义
        const r=dec.decrypt(nal);
        parts.push(Buffer.from([0,0,0,1]), r && r.length>0?r:nal);
      } else {
        // 明文流：保持原始字节
        parts.push(Buffer.from([0,0,0,1]), nal);
      }
    } else {
      // PPS/SEI/AUD 等未加密 NAL：保持原始字节
      parts.push(Buffer.from([0,0,0,1]), nal);
    }
  }
  return Buffer.concat(parts);
}
function remuxSegment(tsBuf, dec){
  const pids=findPids(tsBuf);
  const videoPid=pids.videoPid;
  if(videoPid===null) throw new Error('video pid not found');
  const outPackets=[];
  const liveState={isLive:false};
  let cur=null; let outCc=0; let ccInit=false;
  function flush(){
    if(!cur) return;
    if(cur.bad || cur.es.length===0){ cur=null; return; }
    const es=Buffer.concat(cur.es);
    let newEs;
    try{ newEs=decryptEs(es, dec, {liveState}); }catch(e){ newEs=es; }
    const pes=buildPes(newEs, cur.pts, cur.dts, cur.hasDts, cur.sid, cur.flags1);
    // 视频 PID 的输出 CC 必须全局连续（输出包数与原始不同，不能沿用原始各 PES 的 CC）
    const ccStart = ccInit ? outCc : (cur.cc & 0x0f);
    const {packets, cc}=packetize(pes, videoPid, ccStart, cur.pcr);
    for(const p of packets) outPackets.push(p);
    outCc=cc; ccInit=true;
    cur=null;
  }
  for(let off=0; off+188<=tsBuf.length; off+=188){
    const pkt=tsBuf.subarray(off,off+188);
    if(pkt[0]!==0x47) continue;
    const pid=((pkt[1]&0x1f)<<8)|pkt[2];
    if(pid!==videoPid){ outPackets.push(Buffer.from(pkt)); continue; }
    const pusi=(pkt[1]>>6)&1;
    const afc=(pkt[3]>>4)&3;
    if(pusi){
      flush();
      let p=4; let pcr=null;
      if(afc===3){
        const afLen=pkt[4];
        if(afLen>0 && (pkt[5]&0x10)) pcr=Buffer.from(pkt.subarray(6,12));
        p=5+afLen;
      }
      const pay=pkt.subarray(p,188);
      cur={pts:0,dts:0,hasDts:false,es:[],pcr,cc:pkt[3]&0x0f,bad:true,sid:0xe0,flags1:0xc0};
      if(pay.length>=9 && pay[0]===0&&pay[1]===0&&pay[2]===1){
        const flags=pay[7]; const hlen=pay[8]; const q=9;
        cur.flags1=pay[6];
        cur.sid=pay[3];
        if(flags&0x80) cur.pts=((pay[q]>>1)&7)*4294967296 + (pay[q+1]<<22) + ((pay[q+2]>>1)<<15) + (pay[q+3]<<7) + (pay[q+4]>>1);
        if(flags&0x40){ cur.hasDts=true; cur.dts=((pay[q+5]>>1)&7)*4294967296 + (pay[q+6]<<22) + ((pay[q+7]>>1)<<15) + (pay[q+8]<<7) + (pay[q+9]>>1); }
        cur.es.push(Buffer.from(pay.subarray(9+hlen)));
        cur.bad=false;
      }
    } else if(cur){
      if(afc===2) continue;
      let p=4;
      if(afc===3) p=5+pkt[4];
      if(p<188) cur.es.push(Buffer.from(pkt.subarray(p,188)));
    }
  }
  flush();
  return Buffer.concat(outPackets);
}
module.exports={remuxSegment, splitNals, escapeNal, findPids, decryptEs};
