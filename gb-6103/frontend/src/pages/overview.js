import { api } from "../api/workbench.js";
import { empty, pageHeading, section } from "../components/common/panel.js";
import { status } from "../components/common/status.js";
import { table } from "../components/common/table.js";
import { Actions } from "../constants/states.js";
import { el } from "../utils/dom.js";
import { time } from "../utils/format.js";

const PAGE_SIZE = 25;
const MAX_ROWS = 500;

// 操作记录按原编号倒序翻页：一次查阅固定在打开时已入库的快照，点“更早记录”
// 沿游标继续向最早一笔翻，跨月分表也不漏不重；并发新写入留给下一次查阅。
function auditSection() {
  const content = el("div", {class: "audit-pager"}, el("p", {class: "muted"}, "加载中…"));

  const renderTable = records => table(
    ["动作", "账号", "对象编号", "时间"],
    records.map(item =>
      [Actions[item.action] || item.action, item.actor, item.entity_id, time(item.created_at)]),
    "审计操作记录",
  );

  const render = (records, nextCursor) => {
    content.replaceChildren();
    if (!records.length) {
      content.append(empty("登记、送验与签核会留下操作记录。"));
      return;
    }
    content.append(renderTable(records));
    const foot = el("div", {class: "audit-footer"});
    if (nextCursor && records.length < MAX_ROWS) {
      const more = el("button", {type: "button", class: "button"}, "更早记录");
      const hint = el("span", {class: "muted"}, `已载入 ${records.length} 笔`);
      more.addEventListener("click", async () => {
        more.disabled = true;
        more.textContent = "载入中…";
        try {
          const {body, headers} = await api.auditPage(nextCursor, PAGE_SIZE);
          const merged = [...records, ...body];
          render(merged, headers.get("X-Next-Cursor"));
        } catch (error) {
          more.disabled = false;
          more.textContent = "更早记录";
          hint.textContent = error.message;
        }
      });
      foot.append(more, hint);
    } else {
      foot.append(el("span", {class: "muted"}, nextCursor ? "已达单次查阅上限" : `已到最早一笔，共 ${records.length} 笔`));
    }
    content.append(foot);
  };

  api.auditFirst(PAGE_SIZE)
    .then(({body, headers}) => render(body, headers.get("X-Next-Cursor")))
    .catch(error => content.replaceChildren(empty(`操作记录加载失败：${error.message}`)));

  return section("操作记录", content);
}

export async function overview(config) {
  const [cases, runs] = await Promise.all([api.cases(), api.runs()]);
  const latest = runs[0];
  return el("div", {class: "page overview"},
    pageHeading(config.modules[0], config.team, el("a", {class: "button", href: "#cases"}, config.modules[1])),
    el("div", {class: "feature"},
      el("div", {}, el("h2", {}, config.title), el("p", {}, config.description)),
      el("aside", {}, el("h3", {}, config.direction), el("p", {}, config.mechanism))),
    el("div", {class: "split"},
      section(`现有${config.unit}`,
        cases.length ? table(["编号", "名称", "登记人"], cases.slice(0, 4).map(item => [item.code, item.title, item.created_by]), "近期资料") : empty("进入资料页登记第一条资料。")),
      section("最近执行", latest ?
        el("div", {class: "stack"}, status(latest.status), el("strong", {}, latest.case_title),
          el("a", {href: `#runs/${latest.id}`}, "查看执行进度")) :
        empty("选择演示资料并提交执行，此处会显示处理进度。"))),
    auditSection());
}
