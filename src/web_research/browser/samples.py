"""Built-in, synthetic responses. This module shares no application or account state."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Sample:
    name: str
    html: str
    data: str = ""
    expand: bool = False
    denied: bool = False

    @property
    def url(self):
        return "https://fixture.invalid/" + self.name

    @property
    def resource(self):
        return self.url + "/rows"


def table(rows, *, pending=False):
    state = 'aria-busy="true"' if pending else 'data-ready="yes"'
    return (
        f'<table id="result" {state}>'
        "<thead><tr><th>发行</th><th>盘轨</th><th>编曲</th></tr></thead>"
        f"<tbody>{rows}</tbody></table>"
    )


_ROW = "<tr><td>R7</td><td>1-02</td><td>示例乙</td></tr>"
_DATA = '["R7","1-02","示例乙"]'
_LOAD = """
<script>
(async () => {
  const grid = document.getElementById('result');
  const data = await (await fetch(location.pathname + '/rows')).json();
  const row = grid.tBodies[0].insertRow();
  for (const value of data) row.insertCell().textContent = value;
  grid.removeAttribute('aria-busy');
  grid.dataset.ready = 'yes';
})();
</script>"""
_PENDING = table("", pending=True)
_EXPAND = (
    '<button type="button" id="expand" aria-controls="result">显示署名</button>'
    + table(_ROW.replace("<td>示例乙", "<td hidden>示例乙"))
    + """<script>
    document.getElementById('expand').onclick = () => {
      document.querySelector('#result td[hidden]').hidden = false;
      document.getElementById('result').dataset.expanded = 'yes';
    };
    </script>"""
)
SAMPLES = {
    s.name: s
    for s in (
        Sample("static", table(_ROW)),
        Sample("dynamic", _PENDING + _LOAD, _DATA),
        Sample(
            "response-only", _PENDING + _LOAD.replace("of data)", "of data.slice(0, 2))"), _DATA
        ),
        Sample("expand", _EXPAND, expand=True),
        Sample("hidden", table(_ROW.replace("<td>示例乙", "<td style='display:none'>示例乙"))),
        Sample("version", _PENDING + _LOAD, _DATA.replace("R7", "R9")),
        Sample("login", '<form><input type="password"></form>' + _PENDING),
        Sample("denied", "", denied=True),
        Sample("pending", _PENDING),
        Sample("unexpected", _PENDING + "<script>fetch('/other', {method:'POST'})</script>"),
        Sample(
            "software",
            _PENDING.replace("发行", "工具").replace("盘轨", "版本").replace("编曲", "可用范围")
            + _LOAD,
            '["工具甲","3.1","测试账号"]',
        ),
    )
}
