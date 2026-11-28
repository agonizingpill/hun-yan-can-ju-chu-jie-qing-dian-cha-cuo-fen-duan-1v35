import {el} from '../dom.js';
import {room} from '../banquet-api.js';
import {segments,warningLevel} from '../custody-state.js';
import {action,ratio} from '../forms.js';
import {status,titleBlock} from '../widgets.js';
import {pill} from './pill.js';

const order=['outbound','table','collection'];
const pct=value=>value===null||value===undefined ? '—' : ratio(value);
const signedTime=value=>value ? new Date(value).toLocaleString('zh-CN',{hour12:false}) : '';

function segmentRows(snapshot) {
  return order.map(key=>{
    const line=snapshot.segments[key];
    return el('tr',{},
      el('td',{},segments[key]),
      el('td',{},pct(line.lower)),
      el('td',{},pct(line.upper)),
      el('td',{},pill(warningLevel,line.level)),
      el('td',{},String(line.attributed_loss)),
      el('td',{},String(line.open_loss)));
  });
}

function table(snapshot,frozen) {
  return el('div',{class:'scroll'},el('table',{},
    el('thead',{},el('tr',{},
      el('th',{scope:'col'},'缺件段'),
      el('th',{scope:'col'}, frozen ? '签日下限' : '漏判率下限'),
      el('th',{scope:'col'}, frozen ? '签日上限' : '漏判率上限'),
      el('th',{scope:'col'},'判定'),
      el('th',{scope:'col'},'已锁定缺件（结案归段）'),
      el('th',{scope:'col'},'未结案缺件（可归任一段）'))),
    el('tbody',{},...segmentRows(snapshot))));
}

export async function warnings(root,role) {
  async function load(message,variant) {
    const days=await room.warnings();
    root.replaceChildren(
      titleBlock('曼禾 · 漏判预警','三段缺件日预警（北京时间签入日）',
        '缺件箱按北京时间签入日归日，迟到结案仍算回当天；未结案缺件可归任一段，按有样本分法算各段上下限，无样本留空。上限过两成预警，下限过两成确认。'),
      message?status(message,variant):null,
      days.length ? days.map(day=>{
        const card=el('section',{class:'action'},
          el('h2',{},day.report_date),
          el('p',{},'样本（当天签入清点单） '+day.sample_size+' 箱 · 缺件 '+day.loss_total
            +' · 未结案 '+day.open_loss),
          pill(warningLevel,day.status),
          el('h3',{},'实时预警（归责更正后随原签入日更新）'),
          table(day,false));
        if(day.signed) {
          const snap=day.signed_snapshot;
          card.append(el('h3',{},'已签日报（原数冻结） · '+day.signed_by+' · '+signedTime(day.signed_at)),
            pill(warningLevel,snap.status), table(snap,true));
        } else if(role==='reviewer'&&day.sample_size>0) {
          card.append(action('sign-'+day.report_date,[],'签日报（三段取同一刻的数）',async ()=>{
            await room.signReport(day.report_date);
            await load(day.report_date+' 日报已签，快照已冻结。','ok');
          }));
        } else if(!day.signed) {
          card.append(status('当天无样本，暂无可签日报。'));
        }
        return card;
      }):status('暂无清点签入记录。'));
  }
  await load();
}
