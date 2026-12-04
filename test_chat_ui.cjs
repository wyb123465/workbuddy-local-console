// Offline interaction tests for the actual send() function in dashboard.html.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
const html = fs.readFileSync(path.join(__dirname, 'dashboard.html'), 'utf8');
const script = html.match(/<script>([\s\S]*?)<\/script>/)[1];
new vm.Script(script);
const send = script.slice(script.indexOf('async function send(){'), script.indexOf("document.getElementById('send').onclick"));

class Element {
  constructor() {
    this.children = []; this.textContent = ''; this.innerHTML = '';
    this.disabled = false; this.value = ''; this.classes = [];
    this.classList = {add: name => this.classes.push(name)};
  }
  appendChild(child) {this.children.push(child); return child;}
  prepend(child) {this.children.unshift(child);}
  contains(child) {return this.children.includes(child);}
  querySelector() {return new Element();}
}

async function scenario(events, error) {
  const elements = Object.fromEntries(['sysprompt', 'model', 'send', 'stop'].map(id => [id, new Element()]));
  elements.model.value = 'fake-model';
  const sandbox = {
    document: {getElementById: id => elements[id], createElement: () => new Element()},
    DATA: {chatUrl: '/api/chat'}, history: [], ctrl: null,
    msgs: new Element(), promptEl: new Element(), rich: text => text,
    AbortController, TextDecoder, Error,
  };
  sandbox.addMsg = (_, text) => { const e = new Element(); e.textContent = text; sandbox.msgs.appendChild(e); return e; };
  sandbox.promptEl.value = 'hello';
  const parts = [...events];
  sandbox.fetch = async () => ({ok: true, body: {getReader: () => ({
    read: async () => {
      if (parts.length) return {done: false, value: new TextEncoder().encode(parts.shift())};
      if (error) throw error;
      return {done: true};
    },
  })}});
  vm.createContext(sandbox);
  vm.runInContext(send, sandbox);
  await sandbox.send();
  const assistant = sandbox.msgs.children[1];
  sandbox.meta = assistant.children.at(-1);
  assert.equal(sandbox.ctrl, null);
  assert.equal(elements.send.disabled, false);
  assert.equal(elements.stop.disabled, true);
  return sandbox;
}

async function main() {
  const content = 'data: {"choices":[{"delta":{"content":"partial answer"}}]}\n\n';
  let result = await scenario([content, 'data: [DONE]\n\n']);
  assert.equal(result.history.at(-1).content, 'partial answer');
  assert.ok(!result.meta.textContent.includes('失败'));

  result = await scenario([content]);
  assert.equal(result.history.at(-1).content, 'partial answer');
  assert.ok(result.meta.textContent.includes('响应提前断开'));

  result = await scenario([]);
  assert.equal(result.history.length, 0);
  assert.equal(result.promptEl.value, 'hello');
  assert.ok(result.meta.textContent.includes('响应提前断开'));

  result = await scenario([content], Object.assign(new Error('stop'), {name: 'AbortError'}));
  assert.equal(result.meta.textContent, '已停止');
  assert.equal(result.history.at(-1).content, 'partial answer');

  result = await scenario(['data: {"error":{"message":"upstream failed"}}\n\n']);
  assert.ok(result.meta.textContent.includes('upstream failed'));
  assert.equal(result.history.length, 0);
  console.log('5 chat UI interaction tests passed');
  const badgeCode=script.slice(script.indexOf('function activityBadges('),script.indexOf('function renderSched('));
  const badgesContext={esc:s=>String(s??'').replace(/[<>]/g,c=>c==='<'?'&lt;':'&gt;')};
  vm.createContext(badgesContext);vm.runInContext(badgeCode,badgesContext);
  let badges=badgesContext.activityBadges(true,{ok:true},{reward:100});
  assert.ok(badges.checkin.includes('不适用'));
  assert.ok(badges.travel.includes('不适用'));
  assert.ok(!badges.checkin.includes('已签')&&!badges.travel.includes('+100'));
  badges=badgesContext.activityBadges(false,{ok:true},{action:'claim',reward:10});
  assert.ok(badges.checkin.includes('已签')&&badges.travel.includes('+10'));
  badges=badgesContext.activityBadges(false,{skipped:true,message:'not applicable'},null);
  assert.ok(badges.checkin.includes('不适用')&&!badges.checkin.includes('失败'));
  console.log('3 international activity badge tests passed');
  const quotaCode=script.slice(script.indexOf('function quotaView('),script.indexOf('function render(){'));
  const quotaContext={};vm.createContext(quotaContext);vm.runInContext(quotaCode,quotaContext);
  let quota=quotaContext.quotaView({quotaKnown:true,quotaTotal:1100,quotaRemaining:1100});
  assert.equal(quota.used,'0.00');assert.equal(quota.percent,0);
  quota=quotaContext.quotaView({quotaKnown:true,quotaTotal:100,quotaRemaining:25});
  assert.equal(quota.used,'75.00');assert.equal(quota.percent,75);
  quota=quotaContext.quotaView({quotaKnown:true});
  assert.equal(quota.used,'?');assert.equal(quota.remaining,'?');assert.equal(quota.percent,0);
  console.log('3 account quota display tests passed');
  const rewardsCode=script.slice(script.indexOf('function rewardStatus('),script.indexOf('let rewardBusy='));
  const rewardElement={innerHTML:''};
  const rewardsContext={esc:s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c])),
    fmtTime:t=>t?String(t):'-',document:{getElementById:()=>rewardElement,querySelectorAll:()=>[]}};
  vm.createContext(rewardsContext);vm.runInContext(rewardsCode,rewardsContext);
  assert.ok(rewardsContext.rewardStatus({status:'awaiting_settlement'}).includes('待次日'));
  assert.ok(rewardsContext.rewardStatus({status:'query_failed'}).includes('保留历史'));
  rewardsContext.renderRewards({accounts:[]});assert.ok(rewardElement.innerHTML.includes('添加国际账号'));
  rewardsContext.renderRewards({accounts:[{file:'fake.json',nickname:'Fake',status:'observing',records:[{
    name:'<img src=x onerror=alert(1)>',category:'unclassified',amount:1000,remaining:900,initial:true}]}]});
  assert.ok(rewardElement.innerHTML.includes('来源未确认'));
  assert.ok(!rewardElement.innerHTML.includes('<img src=x'));
  assert.ok(rewardElement.innerHTML.includes('首次核对已有'));
  console.log('4 reward observation UI tests passed');
  const serviceCode=script.slice(script.indexOf('function serviceRow('),script.indexOf('function renderServices('));
  const serviceContext={esc:rewardsContext.esc};vm.createContext(serviceContext);vm.runInContext(serviceCode,serviceContext);
  let row=serviceContext.serviceRow({id:'gateway',label:'模型网关',state:'stopped',port:8317});
  assert.ok(row.includes('已停止'));assert.ok(/data-action="stop"[^>]*disabled/.test(row));
  row=serviceContext.serviceRow({id:'gateway',label:'模型网关',state:'external',port:8317});
  assert.ok(row.includes('旧入口或其他程序'));assert.ok(/data-action="start"[^>]*disabled/.test(row));
  row=serviceContext.serviceRow({id:'scheduler',label:'<script>bad</script>',state:'running',ready:true,pid:123});
  assert.ok(!row.includes('<script>bad'));assert.ok(row.includes('运行中'));
  const actionCode=script.slice(script.indexOf('async function controlServices('),script.indexOf('async function showServiceLog('));
  const controls=Object.fromEntries(['services-message','services-start','services-stop','services-list'].map(id=>[id,new Element()]));
  const controlContext={serviceBusy:false,servicesClosing:false,serviceReconnect:false,
    document:{getElementById:id=>controls[id],querySelectorAll:()=>[]},
    fetch:async(_,options)=>{assert.equal(options.headers['X-WorkBuddy-Control'],'1');return {ok:true,json:async()=>({closing:true})};},
    renderServices:()=>{}};
  vm.createContext(controlContext);vm.runInContext(actionCode,controlContext);
  await controlContext.controlServices('stop','all');
  assert.equal(controlContext.servicesClosing,true);assert.equal(controls['services-start'].disabled,true);
  console.log('4 background service UI tests passed');
}
main().catch(error => {console.error(error); process.exitCode = 1;});
