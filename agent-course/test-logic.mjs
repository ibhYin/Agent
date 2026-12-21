// 逻辑层测试：从 index.html 提取 <script id="logic"> 执行断言。
// 运行：node agent-course/test-logic.mjs
import { readFileSync } from 'node:fs';

let html;
try {
  html = readFileSync(new URL('./index.html', import.meta.url), 'utf8');
} catch (e) {
  console.error('FAIL: 读不到 ./index.html（' + e.code + '）');
  process.exit(1);
}
const m = html.match(/<script id="logic">([\s\S]*?)<\/script>/);
if (!m) { console.error('FAIL: <script id="logic"> 块不存在'); process.exit(1); }
const L = new Function('window', m[1] + '\nreturn CourseLogic;')({});

let passed = 0, failed = 0;
function eq(name, actual, expected) {
  const a = JSON.stringify(actual), e = JSON.stringify(expected);
  if (a === e) { passed++; } else { failed++; console.error(`FAIL ${name}: got ${a}, want ${e}`); }
}

// --- normalizeBlank / judgeBlank ---
eq('normalizeBlank 去首尾空格', L.normalizeBlank(' 工作记忆 '), '工作记忆');
eq('normalizeBlank 忽略大小写', L.normalizeBlank('OK'), 'ok');
eq('normalizeBlank 全角转半角', L.normalizeBlank(' ＵＡ '), 'ua');
eq('normalizeBlank 去掉中间空白', L.normalizeBlank('AI  Labyrinth'), 'ailabyrinth');
eq('normalizeBlank 全角数字', L.normalizeBlank('４２９'), '429');
eq('judgeBlank 接受（带空格）', L.judgeBlank({accept: ['工作记忆']}, ' 工作记忆 '), true);
eq('judgeBlank 拒绝不匹配', L.judgeBlank({accept: ['工作记忆']}, '训练语料'), false);
eq('judgeBlank 多可接受答案', L.judgeBlank({accept: ['token', 'tokens']}, 'tokens'), true);
eq('judgeBlank 大小写', L.judgeBlank({accept: ['stateless']}, 'STATELESS'), true);
eq('judgeBlank 中间多空格', L.judgeBlank({accept: ['AI Labyrinth']}, 'ai labyrinth'), true);
eq('judgeBlank 全角输入', L.judgeBlank({accept: ['stateless']}, 'ＳＴＡＴＥＬＥＳＳ'), true);
eq('judgeBlank 空输入不算对', L.judgeBlank({accept: ['工作记忆']}, '  '), false);
// 自审补的：中文输入法下常见的写法差异
eq('normalizeBlank 去掉标点', L.normalizeBlank('装得像。'), '装得像');
eq('normalizeBlank 去掉连字符和空格', L.normalizeBlank('geo blocking'), 'geoblocking');
eq('judgeBlank 连字符和空格的变体', L.judgeBlank({accept: ['geo-blocking']}, 'Geo Blocking'), true);
eq('judgeBlank User-Agent 的变体', L.judgeBlank({accept: ['User-Agent']}, 'user agent'), true);
eq('judgeBlank 带句号也算对', L.judgeBlank({accept: ['装得像']}, '装得像。'), true);

// --- isSubmitKey：填空里按回车才提交；输入法正在组字时的回车不算 ---
const hasKey = typeof L.isSubmitKey === 'function';
eq('isSubmitKey 普通回车', hasKey ? L.isSubmitKey({key: 'Enter'}) : '(还没有 isSubmitKey)', true);
eq('isSubmitKey 其他键', hasKey ? L.isSubmitKey({key: 'a'}) : '(还没有 isSubmitKey)', false);
eq('isSubmitKey 输入法组字中的回车', hasKey ? L.isSubmitKey({key: 'Enter', isComposing: true}) : '(还没有 isSubmitKey)', false);
eq('isSubmitKey 老浏览器的输入法回车', hasKey ? L.isSubmitKey({key: 'Enter', keyCode: 229}) : '(还没有 isSubmitKey)', false);

// --- 填空错两次给答案：shouldReveal(错了几次)；plainExplain 去掉解析开头的"见 x.y："，给答案时读着是句人话 ---
const hasReveal = typeof L.shouldReveal === 'function' && typeof L.plainExplain === 'function';
eq('shouldReveal 还没答错', hasReveal ? L.shouldReveal(0) : '(还没有 shouldReveal)', false);
eq('shouldReveal 第一次错不给答案', hasReveal ? L.shouldReveal(1) : '(还没有 shouldReveal)', false);
eq('shouldReveal 第二次错给答案', hasReveal ? L.shouldReveal(2) : '(还没有 shouldReveal)', true);
eq('shouldReveal 再多也给', hasReveal ? L.shouldReveal(5) : '(还没有 shouldReveal)', true);
eq('plainExplain 去掉开头的见 x.y：', hasReveal ? L.plainExplain('见 1.2：表格第一行') : '(还没有 plainExplain)', '表格第一行');
eq('plainExplain 没有前缀原样返回', hasReveal ? L.plainExplain('就是这句话') : '(还没有 plainExplain)', '就是这句话');

// --- escHtml ---
eq('escHtml 转义引号尖括号和 &', L.escHtml('a"b<c&d'), 'a&quot;b&lt;c&amp;d');
eq('escHtml 原样放过中文和单引号', L.escHtml("蜜罐's"), "蜜罐's");

// --- srcLabels：出处行的小字，同一个网址只列一次 ---
eq('srcLabels 同一网址只列一次', typeof L.srcLabels === 'function' ? L.srcLabels([{t: 'A', u: 'https://a/'}, {t: 'B', u: 'https://a/'}, {t: 'C', u: 'https://c/'}]) : '(还没有 srcLabels)', 'A · C');
eq('srcLabels 空出处给空串', typeof L.srcLabels === 'function' ? L.srcLabels([]) : '(还没有 srcLabels)', '');

// --- stateKey / PREFIX ---
eq('stateKey 格式', L.stateKey('l1', 'q111'), 'agent-course-v1:l1:q111');
eq('PREFIX 导出', L.PREFIX, 'agent-course-v1');
eq('stateKey 用的是 PREFIX', L.stateKey('l1', 'q111'), L.PREFIX + ':l1:q111');

// --- nextStatus 转换表 ---
eq('null+correct-first', L.nextStatus(null, 'correct-first'), 'ok');
eq('null+wrong', L.nextStatus(null, 'wrong'), 'wrong');
eq('null+again', L.nextStatus(null, 'again'), 'again');
eq('wrong+correct-retry', L.nextStatus('wrong', 'correct-retry'), 'fixed');
eq('wrong+wrong', L.nextStatus('wrong', 'wrong'), 'wrong');
eq('ok+wrong 不回退', L.nextStatus('ok', 'wrong'), 'ok');
eq('fixed+wrong 不回退', L.nextStatus('fixed', 'wrong'), 'fixed');
eq('again+mastered', L.nextStatus('again', 'mastered'), 'fixed');
eq('fixed+mastered 不变', L.nextStatus('fixed', 'mastered'), 'fixed');
eq('ok+mastered 不变', L.nextStatus('ok', 'mastered'), 'ok');

// --- loadState / saveState（store 打桩）---
function makeStore(data) {
  return {
    getItem: (k) => (k in data ? data[k] : null),
    setItem: (k, v) => { data[k] = v; },
    removeItem: (k) => { delete data[k]; },
  };
}
eq('loadState 读本课键、忽略他课', L.loadState(makeStore({
  'agent-course-v1:l1:q111': JSON.stringify({status: 'ok'}),
  'agent-course-v1:l1:q112': JSON.stringify({status: 'again'}),
  'agent-course-v1:l2:q211': JSON.stringify({status: 'ok'}),
}), 'l1', ['q111', 'q112']), {q111: 'ok', q112: 'again'});
eq('loadState 忽略坏 JSON', L.loadState(makeStore({
  'agent-course-v1:l1:q111': 'not-json',
  'agent-course-v1:l1:q112': JSON.stringify({status: 'ok'}),
}), 'l1', ['q111', 'q112']), {q112: 'ok'});
eq('loadState 存储抛异常返回空对象', L.loadState({getItem() { throw new Error('quota'); }}, 'l1', ['q111']), {});

const saveData = {};
L.saveState(makeStore(saveData), 'l1', 'q111', 'fixed');
eq('saveState 写入 JSON', saveData['agent-course-v1:l1:q111'], JSON.stringify({status: 'fixed'}));
let threw = false;
try { L.saveState({setItem() { throw new Error('quota'); }}, 'l1', 'q111', 'ok'); } catch (e) { threw = true; }
eq('saveState 存储抛异常不崩溃', threw, false);

// --- safeStorage：存储被禁（属性访问抛/探针抛）时返回 null，页面不得白屏 ---
const withWindow = (w) => new Function('window', m[1] + '\nreturn CourseLogic;')(w);
const fakeStore = {getItem: () => null, setItem: () => {}, removeItem: () => {}};
eq('safeStorage 可用存储原样返回', withWindow({localStorage: fakeStore}).safeStorage(), fakeStore);
eq('safeStorage 属性访问抛异常返回 null', withWindow({get localStorage() { throw new Error('blocked'); }}).safeStorage(), null);
eq('safeStorage 探针写入抛异常返回 null', (() => {
  const bad = {getItem: () => null, setItem: () => { throw new Error('quota'); }, removeItem: () => {}};
  return withWindow({localStorage: bad}).safeStorage();
})(), null);

// --- lessonStatus / reviewList ---
eq('lessonStatus 未开始', L.lessonStatus({}, ['q1']), 'todo');
eq('lessonStatus 进行中(wrong)', L.lessonStatus({q1: 'ok', q2: 'wrong'}, ['q1', 'q2']), 'in-progress');
eq('lessonStatus 已完成', L.lessonStatus({q1: 'ok', q2: 'fixed'}, ['q1', 'q2']), 'done');
eq('lessonStatus 进行中(again)', L.lessonStatus({q1: 'again'}, ['q1']), 'in-progress');
eq('reviewList 只收 wrong|again', L.reviewList({q1: 'ok', q2: 'wrong', q3: 'again', q4: 'fixed'}), ['q2', 'q3']);

console.log(failed === 0 ? `ALL PASS (${passed} assertions)` : `${failed} FAILED, ${passed} passed`);
process.exit(failed === 0 ? 0 : 1);
