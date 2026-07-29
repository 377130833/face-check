let stream;
const guideStyle=document.createElement('style');
guideStyle.textContent='.guide-oval{width:52%;height:78%}.registration-stage .guide-oval,.registration-stage .guide-dial{display:none}.registration-stage .direction-arrow{font-size:64px;font-weight:900;line-height:1;color:#fff;text-shadow:0 2px 6px #000}.registration-stage .direction-arrow.pending{color:#facc15}.registration-stage .direction-arrow.captured{color:#22c55e}.registration-stage .capture-prompt{position:absolute;left:8%;right:8%;top:67%;margin:0;color:#fff;text-align:center;font-weight:700;font-size:16px;line-height:1.45;text-shadow:0 2px 5px #000}.registration-stage .capture-prompt.warning{color:#facc15}.registration-stage .capture-prompt.captured{color:#22c55e}';
document.head.appendChild(guideStyle);
const loginGuideStyle=document.createElement('style');
loginGuideStyle.textContent='.login-stage .guide-oval{display:none}.login-stage .action-arrow{position:absolute;left:50%;top:43%;transform:translate(-50%,-50%);font-size:68px;font-weight:900;line-height:1;color:#facc15;text-shadow:0 2px 6px #000}.login-stage .action-arrow.verified{color:#22c55e}.login-stage .action-arrow.failed{color:#ef4444}.login-stage .login-prompt{position:absolute;left:8%;right:8%;top:63%;margin:0;color:#fff;text-align:center;font-weight:700;font-size:16px;line-height:1.45;text-shadow:0 2px 5px #000}.login-stage .login-prompt.verified{color:#22c55e}.login-stage .login-prompt.failed{color:#facc15}';
document.head.appendChild(loginGuideStyle);
const feedbackStyle=document.createElement('style');
feedbackStyle.textContent='.registration-stage .direction-arrow.warning{color:#f59e0b}.login-stage .login-prompt.processing{color:#fff}';
document.head.appendChild(feedbackStyle);
const poses = ['center', 'left', 'right', 'up', 'down'];
const poseText = {center:'请正对摄像头', left:'请向左转头', right:'请向右转头', up:'请稍微抬头', down:'请稍微低头'};
const detectedPoseText = {center:'正对摄像头', left:'向左转头', right:'向右转头', up:'抬头', down:'低头'};
const poseArrow = {center:'●', left:'←', right:'→', up:'↑', down:'↓'};

// Camera coordinates are opposite to a user's perceived left/right. Keep server
// pose codes unchanged, but render the direction the user must physically follow.
const userPoseText = {center:'请正对摄像头', left:'请向右转头', right:'请向左转头', up:'请稍微抬头', down:'请稍微低头'};
const userPoseArrow = {center:'●', left:'→', right:'←', up:'↑', down:'↓'};

async function startCamera() {
  stream = await navigator.mediaDevices.getUserMedia({
    video:{width:{ideal:480},height:{ideal:360},frameRate:{ideal:24,max:30}},
    audio:false
  });
  const video = document.querySelector('#camera');
  video.srcObject = stream;
  await new Promise(resolve => {
    if (video.readyState >= HTMLMediaElement.HAVE_CURRENT_DATA) return resolve();
    video.addEventListener('loadeddata', resolve, {once:true});
  });
  await video.play();
}
function setStatus(text) { document.querySelector('#status').textContent = text; }
function setCaptureHint(text) { const hint = document.querySelector('#capture-hint'); if (hint) hint.textContent = text; }
function wait(ms) { return new Promise(resolve => setTimeout(resolve, ms)); }
async function captureFrame() {
  const video = document.querySelector('#camera');
  if (!video.videoWidth || !video.videoHeight) throw Error('摄像头正在启动，请稍候再开始录入');
  const canvas = document.createElement('canvas');
  const scale = Math.min(1, 480 / Math.max(video.videoWidth, video.videoHeight));
  canvas.width = Math.round(video.videoWidth * scale);
  canvas.height = Math.round(video.videoHeight * scale);
  canvas.getContext('2d').drawImage(video, 0, 0);
  return canvas.toDataURL('image/jpeg', .75);
}
async function frames(progress, count=4, interval=120) { const out=[]; for(let i=0;i<count;i++){out.push(await captureFrame());if(progress)progress(i+1,count);await wait(interval);} return out; }
async function captureActionFrames(seconds, progress) {
  const out=[];
  const deadline=Date.now()+Math.round(seconds*1000);
  while(Date.now()<deadline) {
    out.push(await captureFrame());
    if(progress) progress(out.length);
    await wait(160);
  }
  return out;
}
async function post(url, body) {
  const response = await fetch(url,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
  const data = await response.json(); if(!response.ok) throw Error(data.error || '操作失败'); return data;
}
async function warmEnrollment() {
  const response = await fetch('/api/enrollment-ready');
  if (!response.ok) throw Error('人脸检测初始化失败，请刷新页面后重试');
}
async function warmModels(url) {
  const response = await fetch(url);
  if (!response.ok) throw Error('模型初始化失败');
}
function cameraError(error) { setStatus(`无法打开摄像头：${error.message}。请检查浏览器摄像头权限。`); }
function setFaceStatus(text, state) { const status=document.querySelector('#face-status'); if(status)status.textContent=text; const oval=document.querySelector('#face-dialog .guide-oval'); if(oval){oval.classList.remove('processing','verified','failed');if(state)oval.classList.add(state);} }
function updateProgress(done, target) {
  const arrow = document.querySelector('#direction-arrow');
  if (arrow) arrow.textContent = poseArrow[target] || '✓';
}
function flashCaptured(finalCapture) {
  const oval = document.querySelector('.guide-oval');
  if (!oval) return;
  oval.classList.add('captured');
  if (!finalCapture) setTimeout(() => oval.classList.remove('captured'), 450);
}
function bindRegister() {
  startCamera().then(() => {
    warmEnrollment().catch(() => {});
    warmModels('/api/registration-template-ready').catch(() => {});
  }).catch(cameraError);
  let registrationInProgress = false;
  document.querySelector('#register-form').onsubmit = async event => {
    event.preventDefault();
    if (registrationInProgress) return;
    registrationInProgress = true;
    const submitButton = event.currentTarget.querySelector('button');
    submitButton.disabled = true;
    const form = new FormData(event.target); const collected = new Map(); let lastError = '';
    setStatus('正在准备人脸检测，首次启动可能需要几秒...');
    setCaptureHint('距离合适时，脸部会位于白色椭圆内并占据约三分之二。');
    while (collected.size < poses.length) {
      const target = poses.find(pose => !collected.has(pose)); updateProgress(collected, target);
      setStatus(target === 'center' ? '请正对摄像头，保持脸部位于白色椭圆内' : `请缓慢完成：${poseText[target]}`);
      setCaptureHint(target === 'center' ? '太小请靠近；脸部遮住白色椭圆时请后退一点。' : '保持距离不变，只按箭头方向缓慢转头。');
      try {
        const frame = await captureFrame(); const result = await post('/api/enrollment-frame', {frame, target});
        if (result.pose === target) {
          collected.set(target, frame); flashCaptured(collected.size === poses.length);
          setStatus(`已采集 ${collected.size}/5，请继续`); lastError = '';
        } else {
          setStatus(`当前检测到：${detectedPoseText[result.pose] || '请保持脸部在椭圆内'}；目标：${poseText[target]}`);
        }
      } catch (error) { if (error.message !== lastError) setStatus(error.message); lastError = error.message; await wait(250); }
      await wait(100);
    }
    updateProgress(collected, null); setStatus('姿态采集完成，正在创建人脸模板...');
    try {
      const data = await post('/api/register',{username:form.get('username'),password:form.get('password'),frames:poses.map(pose => collected.get(pose))});
      setStatus(data.message); location.href='/login';
    } catch(error) {
      document.querySelector('.guide-oval').classList.remove('captured');
      document.querySelector('.guide-oval').classList.add('failed');
      setStatus(error.message);
      registrationInProgress = false;
      submitButton.disabled = false;
    }
  };
}
function bindRegisterModern() {
  const formElement=document.querySelector('#register-form');
  const stage=formElement.querySelector('.capture-stage');
  const guide=stage.querySelector('.face-guide');
  stage.classList.add('registration-stage');
  guide.querySelector('.guide-dial')?.remove();
  guide.querySelector('.guide-oval')?.remove();
  const arrow=guide.querySelector('#direction-arrow');
  const prompt=document.createElement('p');
  prompt.id='capture-prompt';
  prompt.className='capture-prompt';
  guide.appendChild(prompt);
  document.querySelector('#status').style.display='none';
  const legacyHint=document.querySelector('#capture-hint');
  if(legacyHint) legacyHint.style.display='none';

  const setGuide=(text,state='pending',target='center')=>{
    prompt.textContent=text;
    prompt.className=`capture-prompt ${state}`;
    arrow.textContent=userPoseArrow[target] || '●';
    arrow.className=`direction-arrow ${state}`;
  };
  startCamera().then(()=>{
    setGuide('请正对摄像头，系统将依次采集五个角度。');
    warmEnrollment().catch(()=>{});
    warmModels('/api/registration-template-ready').catch(()=>{});
  }).catch(error=>setGuide(`无法打开摄像头：${error.message}`,'warning'));

  let registrationInProgress=false;
  formElement.onsubmit=async event=>{
    event.preventDefault();
    if(registrationInProgress) return;
    registrationInProgress=true;
    const submitButton=event.currentTarget.querySelector('button');
    submitButton.disabled=true;
    const form=new FormData(event.target);
    const collected=new Map();
    let pendingError='';
    let errorRepeats=0;
    while(collected.size<poses.length) {
      const target=poses.find(pose=>!collected.has(pose));
      setGuide(target==='center' ? '请正对摄像头' : `请缓慢完成：${userPoseText[target]}`,'pending',target);
      try {
        const frame=await captureFrame();
        const result=await post('/api/enrollment-frame',{frame,target});
        pendingError=''; errorRepeats=0;
        if(result.pose===target) {
          collected.set(target,frame);
          setGuide(`已完成 ${collected.size}/5`,'captured',target);
          await wait(520);
        }
      } catch(error) {
        if(error.message===pendingError) errorRepeats++;
        else { pendingError=error.message; errorRepeats=1; }
        if(errorRepeats>=2) setGuide(error.message,'warning',target);
        await wait(220);
      }
      await wait(170);
    }
    setGuide('姿态采集完成，正在创建人脸模板…','captured','center');
    try {
      const data=await post('/api/register',{username:form.get('username'),password:form.get('password'),frames:poses.map(pose=>collected.get(pose))});
      setGuide(data.message,'captured','center');
      location.href='/login';
    } catch(error) {
      setGuide(error.message,'warning','center');
      registrationInProgress=false;
      submitButton.disabled=false;
    }
  };
}

function bindLogin() {
  let challenge=[];
  document.querySelector('#login-form').onsubmit=async event=>{event.preventDefault();try{const f=new FormData(event.target),d=await post('/api/password-login',{username:f.get('username'),password:f.get('password')});challenge=d.challenge;setStatus(d.message);document.querySelector('#face-dialog').showModal();const cameraPromise=startCamera();warmModels('/api/login-ready').catch(()=>{});await cameraPromise}catch(error){setStatus(error.message)}};
  document.querySelector('#verify-face').onclick=async event=>{
    const button=event.currentTarget; button.disabled=true;
    try {
      setFaceStatus('第一步：正在检查画面质量并采集活体画面 0/6...','processing');
      const captured=await frames((current,total)=>setFaceStatus(`第一步：正在检查画面质量并采集活体画面 ${current}/${total}...`,'processing'),6,120);
      const first=await post('/api/verify-face',{frames:captured});
      challenge=first.challenge;
      for(let index=0;index<challenge.length;index++) {
        let accepted=false;
        for(let attempt=0;attempt<2&&!accepted;attempt++) {
          setFaceStatus(`第 ${index+1}/${challenge.length} 步：请${challenge[index]}，保持到下一步提示。`,'processing');
          await wait(450);
          const segment=await captureActionFrames(first.action_seconds || 2.4, current=>{
            setFaceStatus(`第 ${index+1}/${challenge.length} 步：请${challenge[index]}，正在采集 ${current} 帧。`,'processing');
          });
          try {
            setGuide(`第 ${index+1}/${challenge.length} 步：正在由服务端核验…`,'processing',action);
            const step=await post('/api/verify-challenge-step',{frames:segment,challenge_token:first.challenge_token});
            if(step.message) {
              setFaceStatus('人脸验证通过','verified');
              await wait(250); location.href='/success'; return;
            }
            accepted=true;
          } catch(error) {
            if(attempt===1) throw error;
            setFaceStatus(`当前动作未通过，准备重新采集：${error.message}`,'failed');
            await wait(900);
          }
        }
      }
    } catch(error) {
      setFaceStatus(error.message,'failed'); button.disabled=false;
    }
  };
}
function bindLoginModern() {
  let challenge=[];
  let challengeActions=[];
  let activeAction='center';
  const dialog=document.querySelector('#face-dialog');
  const stage=dialog.querySelector('.capture-stage');
  const guide=stage.querySelector('.face-guide');
  stage.classList.add('login-stage');
  const legacyStatus=dialog.querySelector('#face-status');
  if(legacyStatus) legacyStatus.style.display='none';
  const arrow=document.createElement('div');
  arrow.className='action-arrow';
  guide.appendChild(arrow);
  const prompt=document.createElement('p');
  prompt.className='login-prompt';
  guide.appendChild(prompt);
  const actionArrow={center:'●',left:'→',right:'←',mouth:'↕'};
  const actionText={center:'请正对摄像头',left:'请向右转头',right:'请向左转头',mouth:'请张开嘴巴'};
  const setGuide=(text,state='processing',action='center')=>{
    arrow.textContent=actionArrow[action] || '●';
    arrow.className=`action-arrow ${state}`;
    prompt.textContent=text;
    prompt.className=`login-prompt ${state}`;
  };

  document.querySelector('#login-form').onsubmit=async event=>{
    event.preventDefault();
    try {
      const form=new FormData(event.target);
      const data=await post('/api/password-login',{username:form.get('username'),password:form.get('password')});
      challenge=data.challenge;
      dialog.showModal();
      const verifyButton=document.querySelector('#verify-face');
      verifyButton.disabled=true;
      setGuide('正在准备人脸验证，请稍候。');
      const cameraPromise=startCamera();
      const modelPromise=warmModels('/api/login-ready').catch(()=>{});
      await Promise.all([cameraPromise,modelPromise]);
      verifyButton.disabled=false;
      setGuide('请正对摄像头，点击开始人脸验证。');
    } catch(error) { setStatus(error.message); }
  };

  document.querySelector('#verify-face').onclick=async event=>{
    const button=event.currentTarget;
    button.disabled=true;
    try {
      setGuide('正在检查画面质量并采集活体画面 0/6…','processing','center');
      const captured=await frames((current,total)=>{
        setGuide(`正在检查画面质量并采集活体画面 ${current}/${total}…`,'processing','center');
      },6,120);
      setGuide('活体画面采集完成，正在由服务端核验…','verified','center');
      const first=await post('/api/verify-face',{frames:captured});
      setGuide('静默活体检测通过','verified','center');
      await wait(320);
      challenge=first.challenge;
      challengeActions=first.challenge_actions || [];
      for(let index=0;index<challenge.length;index++) {
        const action=challengeActions[index] || 'center';
        activeAction=action;
        const instruction=actionText[action] || challenge[index];
        let accepted=false;
        for(let attempt=0;attempt<2&&!accepted;attempt++) {
          setGuide(`第 ${index+1}/${challenge.length} 步：${instruction}`,'processing',action);
          await wait(420);
          const segment=await captureActionFrames(first.action_seconds || 2.2,current=>{
            setGuide(`第 ${index+1}/${challenge.length} 步：${instruction}，采集 ${current} 帧`,'processing',action);
          });
          try {
            setGuide(`第 ${index+1}/${challenge.length} 步：画面采集完成，正在由服务端核验…`,'verified',action);
            const step=await post('/api/verify-challenge-step',{frames:segment,challenge_token:first.challenge_token});
            if(step.message) {
              setGuide('人脸验证通过','verified',action);
              await wait(300);
              location.href='/success';
              return;
            }
            accepted=true;
            setGuide(`第 ${index+1}/${challenge.length} 步已完成`,'verified',action);
            await wait(360);
          } catch(error) {
            if(attempt===1) throw error;
            setGuide(`当前动作未通过，准备重试`,'failed',action);
            await wait(850);
          }
        }
      }
    } catch(error) {
      setGuide(error.message,'failed',activeAction);
      button.disabled=false;
    }
  };
}

window.addEventListener('DOMContentLoaded',()=>{if(document.querySelector('#register-form'))bindRegisterModern();if(document.querySelector('#login-form'))bindLoginModern()});
