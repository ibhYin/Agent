// 课程数据铁律校验：运行 node agent-course/test-data.mjs
// 先用故意违规的样例证明每条规则抓得住违规，再校验 index.html 里真实的 COURSE。
// 加 --stage1 时，另外要求第 1 课可学（阶段 1 的交付条件）。
import { readFileSync } from 'node:fs';

const STRICT = process.argv.includes('--stage1');

const html = readFileSync(new URL('./index.html', import.meta.url), 'utf8');

// 从页面源码里取出课程数据。浏览器里这段是脚本而不是裸 JSON：
// 少了开头的 const COURSE = ，页面会直接报“课程数据没有加载成功”，所以前缀缺失也算错
function parseCourse(src) {
  const m = src.match(/<script id="course-data">([\s\S]*?)<\/script>/);
  if (!m) return {course: null, err: '找不到 <script id="course-data"> 块'};
  const body = m[1].trim().replace(/;\s*$/, '');
  if (!/^const COURSE\s*=\s*\[/.test(body)) return {course: null, err: 'course-data 块不是以 const COURSE = [ 开头'};
  try { return {course: JSON.parse(body.replace(/^const COURSE\s*=\s*/, '')), err: ''}; }
  catch (e) { return {course: null, err: '课程数据不是合法 JSON：' + e.message}; }
}

const parsed = parseCourse(html);
const COURSE = parsed.course, parseErr = parsed.err;

let failed = 0;
function check(name, cond, detail = '') {
  if (!cond) { failed++; console.error(`FAIL ${name}${detail ? ': ' + detail : ''}`); }
}

// 样例：故意去掉前缀，解析必须报错（2026-12-21 拼装页面时真丢过这一行，旧测试因为把前缀当可选项而放过）
check('样例：去掉 const COURSE = 前缀要报错',
  parseCourse(html.replace('const COURSE =', '')).err.includes('const COURSE'), '没报错');

// ---- 校验器：违规返回字符串数组（前缀 R0~R8），空数组 = 通过 ----
const isHttp = (u) => typeof u === 'string' && /^https?:\/\//.test(u);
// 整理者自起的分类名：行业里没人这么说
// 本课暂无。读者指出哪个词是整理者自起的名字，就加进来，R10 会拦住它
const MADE_UP = [];
const plain = (h) => String(h).replace(/<[^>]+>/g, '');     // 去标签，用来查填空答案在不在正文里

function validateCourse(course) {
  const errs = [];
  const push = (r, msg) => errs.push(`${r}: ${msg}`);
  if (!Array.isArray(course) || course.length === 0) return ['R0: COURSE 必须是非空数组'];
  const lessonIds = new Set(), nums = new Set(), sectionIds = new Set(), quizIds = new Set();

  for (const l of course) {
    if (!l || typeof l.id !== 'string' || !l.id) { push('R6', '有课缺少 id'); continue; }
    if (lessonIds.has(l.id)) push('R6', `课 id 重复 ${l.id}`);
    lessonIds.add(l.id);
    if (!Number.isInteger(l.num)) push('R6', `课 ${l.id} 的 num 不是整数`);
    else if (nums.has(l.num)) push('R6', `课 num 重复 ${l.num}`);
    else nums.add(l.num);
    if (typeof l.title !== 'string' || !l.title.trim()) push('R0', `课 ${l.id} 缺 title`);
    if (typeof l.sub !== 'string' || !l.sub.trim()) push('R0', `课 ${l.id} 缺 sub`);
    if (l.more && !(typeof l.more.t === 'string' && l.more.t && typeof l.more.u === 'string' && l.more.u.endsWith('.md'))) {
      push('R0', `课 ${l.id} 的 more 需有 t 和指向 .md 的 u`);
    }
    if (l.wip) {
      if (l.sections) push('R6', `建设中的课 ${l.id} 不该有 sections`);
      continue;
    }
    if (!Array.isArray(l.sections)) { push('R0', `课 ${l.id} 缺 sections`); continue; }
    if (l.sections.length < 3 || l.sections.length > 6) push('R5', `课 ${l.id} 有 ${l.sections.length} 个小节，不在 3~6`);

    const seen = new Set();
    const kinds = {choice: 0, blank: 0, qa: 0};
    const okIdx = []; // R11：每道单选正确选项的排位（0 起）
    let total = 0;
    for (const sec of l.sections) {
      if (!sec || typeof sec.id !== 'string' || !sec.id) { push('R6', `课 ${l.id} 有小节缺 id`); continue; }
      if (sectionIds.has(sec.id)) push('R6', `小节 id 重复 ${sec.id}`);
      sectionIds.add(sec.id);
      const hm = typeof sec.heading === 'string' ? sec.heading.match(/^(\d+)\.(\d+) (.+)$/) : null;
      if (!hm) push('R0', `小节 ${sec.id} 的 heading 要写成"x.y 名字"：${sec.heading}`);
      else if (Number(hm[1]) !== l.num) push('R0', `小节 ${sec.id} 的编号 ${hm[1]}.${hm[2]} 对不上课号 ${l.num}`);
      if (!Array.isArray(sec.blocks) || sec.blocks.length === 0) { push('R0', `小节 ${sec.id} 没有 blocks`); continue; }
      if (sec.blocks[0].type !== 'text') push('R0', `小节 ${sec.id} 的第一块必须是正文`);

      let nq = 0;
      for (const b of sec.blocks) {
        if (b.type === 'text') {
          if (typeof b.html !== 'string' || !b.html.trim()) push('R0', `小节 ${sec.id} 有空的正文块`);
          if (/[「」]/.test(b.html || '')) push('R8', `小节 ${sec.id} 的正文里出现了「或」，原话放进出处条的 q`);
          const list = Array.isArray(b.src) ? b.src : [];
          if (b.src !== undefined && !Array.isArray(b.src)) push('R7', `小节 ${sec.id} 的 src 必须是数组`);
          for (const s of list) {
            if (!(s && typeof s.t === 'string' && s.t && isHttp(s.u))) push('R0', `小节 ${sec.id} 的出处条目缺 t，或 u 不是 http(s) 地址`);
            if (s && s.q !== undefined && (typeof s.q !== 'string' || !s.q.trim())) push('R0', `小节 ${sec.id} 的出处条目 q 为空`);
          }
          if (list.length === 0 && !/整理者提示|我的判断|我起的/.test(b.html || '')) push('R7', `小节 ${sec.id} 的正文没有出处，也没写明是整理者的话`);
          // R10：整理者自己起的分类名不能进课程（读者 2026-12-20 的反馈：拿自己起的名字出题，没营养、误导人）
          for (const w of MADE_UP) if ((b.html || '').includes(w)) push('R10', `小节 ${sec.id} 的正文里出现了自起的名字“${w}”`);
          continue;
        }
        if (b.type !== 'quiz') { push('R0', `小节 ${sec.id} 有未知类型的块：${b.type}`); continue; }
        nq++; total++;
        if (typeof b.id !== 'string' || !b.id) { push('R6', `小节 ${sec.id} 有题缺 id`); continue; }
        if (quizIds.has(b.id)) push('R6', `题目 id 重复 ${b.id}`);
        quizIds.add(b.id);
        if (!(b.kind in kinds)) { push('R0', `${b.id} 的 kind 非法：${b.kind}`); continue; }
        kinds[b.kind]++;
        if (typeof b.prompt !== 'string' || !b.prompt.trim()) push('R0', `${b.id} 缺题干`);
        {
          const texts = [b.prompt, b.explain, b.answer].concat(b.accept || [], (b.options || []).map((o) => o && o.t), b.points || []);
          for (const t of texts) for (const w of MADE_UP) if (typeof t === 'string' && t.includes(w)) push('R10', `${b.id} 里出现了自起的名字“${w}”`);
        }

        // R1：答案在上文
        if (b.ref !== sec.id && !seen.has(b.ref)) push('R1', `${b.id} 的 ref ${b.ref} 不在上文小节中`);
        // R4：解析指回 ref 小节
        const refSec = l.sections.find((s) => s && s.id === b.ref);
        const refNum = refSec && typeof refSec.heading === 'string' ? refSec.heading.split(' ')[0] : null;
        if (typeof b.explain !== 'string' || !b.explain.startsWith('见 ')) push('R4', `${b.id} 的 explain 要以"见 "开头`);
        else if (refNum && !b.explain.startsWith('见 ' + refNum)) push('R4', `${b.id} 的解析写的是"${b.explain.slice(0, 7)}"，但它 ref 的小节是 ${refNum}`);

        if (b.kind === 'choice') {
          const opts = b.options;
          if (!Array.isArray(opts) || opts.length < 3 || opts.length > 4) push('R2', `${b.id} 的选项要 3~4 个`);
          else {
            if (opts.filter((o) => o && o.ok).length !== 1) push('R2', `${b.id} 必须恰好一个正确选项`);
            if (opts.some((o) => !o || typeof o.t !== 'string' || !o.t.trim())) push('R0', `${b.id} 有空的选项`);
          }
          if (Array.isArray(opts) && opts.length >= 3 && opts.length <= 4) okIdx.push(opts.findIndex((o) => o && o.ok));
        } else if (b.kind === 'blank') {
          if (typeof b.prompt === 'string' && !b.prompt.includes('____')) push('R0', `${b.id} 的填空题干要含 ____`);
          if (!Array.isArray(b.accept) || b.accept.length === 0) push('R3', `${b.id} 的 accept 不能为空`);
          else {
            const refText = refSec ? plain(refSec.blocks.filter((x) => x.type === 'text').map((x) => x.html || '').join('')) : '';
            for (const a of b.accept) {
              if (typeof a !== 'string' || !a) { push('R3', `${b.id} 的 accept 有空值`); continue; }
              if (a !== a.trim()) push('R3', `${b.id} 的答案"${a}"首尾有空格`);
              if (refSec && !refText.includes(a)) push('R3', `${b.id} 的答案"${a}"没有逐字出现在 ref 小节的正文里`);
            }
          }
        } else {
          if (typeof b.answer !== 'string' || !b.answer.trim()) push('R4', `${b.id} 缺参考答案`);
          if (!Array.isArray(b.points) || b.points.length === 0 || b.points.some((p) => typeof p !== 'string' || !p.trim())) push('R4', `${b.id} 缺自评要点 points`);
        }
      }
      if (nq < 1 || nq > 3) push('R5', `小节 ${sec.id} 有 ${nq} 题，不在 1~3`);
      seen.add(sec.id);
    }
    if (total < 6 || total > 18) push('R5', `课 ${l.id} 总题数 ${total}，不在 6~18`);
    if (okIdx.length >= 4) {
      const cnt = {};
      for (const i of okIdx) cnt[i] = (cnt[i] || 0) + 1;
      const limit = Math.ceil(okIdx.length / 2);
      for (const [i, c] of Object.entries(cnt))
        if (c > limit) push('R11', `课 ${l.id} 有 ${c} 道单选的正确选项都排在第 ${Number(i) + 1} 个，超过一半（${okIdx.length} 道里上限 ${limit}）`);
    }
    for (const k of ['choice', 'blank', 'qa']) if (kinds[k] === 0) push('R5', `课 ${l.id} 缺题型 ${k}`);
    if (kinds.blank < kinds.choice) push('R5', `课 ${l.id} 填空 ${kinds.blank} 题，少于单选 ${kinds.choice} 题`);
    if (kinds.blank < kinds.qa) push('R5', `课 ${l.id} 填空 ${kinds.blank} 题，少于问答 ${kinds.qa} 题`);
  }
  return errs;
}

// ---- 样例：一节合法的完整课（9.1~9.5，每小节 3 题：单选、填空、问答；9.5 第三题是填空）----
// 合计 15 题：填空 6、单选 5、问答 4
const q = (id, kind, ref, n, extra) => Object.assign({type: 'quiz', id, kind, ref, prompt: kind === 'blank' ? '____' : 'p', explain: `见 9.${n}：解析`}, extra);
// R11 样例要求正确选项分散：第 k 个小节把正确答案轮转到第 k%3 个排位
const rot = (k) => {
  const o = [{t: 'token', ok: true}, {t: 'stateless', ok: false}, {t: 'context rot', ok: false}];
  const ok = o.splice(0, 1)[0];
  o.splice(k % 3, 0, ok);
  return o;
};
function fullLesson() {
  const sections = [];
  for (let i = 1; i <= 5; i++) {
    const id = `s9${i}`;
    const third = i <= 4
      ? q(`q9${i}c`, 'qa', id, i, {answer: 'a', points: ['token']})
      : q(`q9${i}c`, 'blank', id, i, {accept: ['stateless']});
    sections.push({
      id, heading: `9.${i} 测试小节`,
      blocks: [
        {type: 'text', html: "<p>这里有 token 和 stateless 以及 context rot。</p><p class='jargon'><span>外行话</span>：x<br><span>内行话</span>：y</p>",
         src: [{t: '测试出处', u: 'https://example.com/', q: 'token'}]},
        q(`q9${i}a`, 'choice', id, i, {options: rot(i - 1)}),
        q(`q9${i}b`, 'blank', id, i, {accept: ['token']}),
        third,
      ],
    });
  }
  return {id: 'l9', num: 9, title: '测试课', sub: '测试', wip: false, sections};
}
const clone = (x) => JSON.parse(JSON.stringify(x));

check('样例自身合法', validateCourse([fullLesson()]).length === 0, JSON.stringify(validateCourse([fullLesson()])));

function mut(name, rule, mutate) {
  const fx = fullLesson();
  mutate(fx);
  const errs = validateCourse([fx]);
  check(`样例：${name}`, errs.some((e) => e.startsWith(rule)), `期望命中 ${rule}，实际 ${JSON.stringify(errs)}`);
}
const S = (fx, i) => fx.sections[i].blocks;

mut('kind 非法', 'R0', (fx) => { S(fx, 0)[1].kind = 'judge'; });
mut('小节第一块不是正文', 'R0', (fx) => { [S(fx, 0)[0], S(fx, 0)[1]] = [S(fx, 0)[1], S(fx, 0)[0]]; });
mut('heading 编号对不上课号', 'R0', (fx) => { fx.sections[0].heading = '8.1 测试小节'; });
mut('出处条目网址不是 http', 'R0', (fx) => { S(fx, 0)[0].src[0].u = 'ftp://example.com/'; });
mut('填空题干没有 ____', 'R0', (fx) => { S(fx, 0)[2].prompt = '没有空'; });
mut('ref 指向不存在的小节', 'R1', (fx) => { S(fx, 0)[1].ref = 's99'; });
mut('两个正确选项', 'R2', (fx) => { S(fx, 0)[1].options[0].ok = true; S(fx, 0)[1].options[1].ok = true; S(fx, 0)[1].options[2].ok = false; });
mut('只有两个选项', 'R2', (fx) => { S(fx, 0)[1].options.pop(); });
mut('答案不在正文', 'R3', (fx) => { S(fx, 0)[2].accept = ['不存在的词']; });
mut('答案带首尾空格', 'R3', (fx) => { S(fx, 0)[2].accept = [' token ']; });
mut('单选正确选项全在第一个', 'R11', (fx) => { for (let i = 0; i < 5; i++) { const o = S(fx, i)[1].options; o.forEach((x) => { x.ok = false; }); o[0].ok = true; } });
mut('解析没写"见 "', 'R4', (fx) => { S(fx, 0)[1].explain = '好解析'; });
mut('解析指错小节', 'R4', (fx) => { S(fx, 1)[1].explain = '见 9.1：解析'; });
mut('问答缺要点', 'R4', (fx) => { delete S(fx, 0)[3].points; });
mut('小节一道题都没有', 'R5', (fx) => { S(fx, 0).splice(1, 3); });
mut('总题数 5', 'R5', (fx) => { for (let i = 0; i < 5; i++) S(fx, i).splice(1, 3); S(fx, 0).splice(1, 1); });
mut('缺问答', 'R5', (fx) => { for (let i = 0; i < 4; i++) S(fx, i)[3] = q(`q9${i + 1}c`, 'blank', `s9${i + 1}`, i + 1, {accept: ['stateless']}); });
mut('填空少于单选', 'R5', (fx) => { S(fx, 0)[2] = q('q91b', 'choice', 's91', 1, {options: [{t: 'token', ok: true}, {t: 'stateless', ok: false}, {t: 'context rot', ok: false}]}); });
mut('小节有 7 个', 'R5', (fx) => { for (let i = 6; i <= 7; i++) fx.sections.push(clone(fx.sections[4])); });
mut('题目 id 重复', 'R6', (fx) => { S(fx, 1)[1].id = 'q91a'; });
mut('建设中的课带 sections', 'R6', (fx) => { fx.wip = true; });
mut('正文没出处也没标记', 'R7', (fx) => { delete S(fx, 0)[0].src; });
mut('正文里带「」', 'R8', (fx) => { S(fx, 0)[0].html += '<p>「原话」</p>'; });

// ---- 真实 COURSE ----
check('course-data 能按 JSON 解析', COURSE !== null, parseErr);
if (COURSE) {
  check('共 20 课', COURSE.length === 20, `实际 ${COURSE.length}`);
  const open = COURSE.filter((l) => l && !l.wip).map((l) => l.id).sort((a, b) => Number(a.slice(1)) - Number(b.slice(1)));
  check('可学的课从第 1 课起连续，后面全是建设中', open.every((id, i) => id === `l${i + 1}`), `实际 ${JSON.stringify(open)}`);
  if (STRICT) check('阶段 1：从第 1 课起连续可学', open.length > 0 && open[0] === 'l1' && open.every((id, i) => id === `l${i + 1}`), `实际 ${open.join()}`);
  const errs = validateCourse(COURSE);
  check('铁律校验通过', errs.length === 0, JSON.stringify(errs, null, 2));
}

console.log(failed === 0 ? 'DATA PASS' : `${failed} FAILED`);
process.exit(failed === 0 ? 0 : 1);
