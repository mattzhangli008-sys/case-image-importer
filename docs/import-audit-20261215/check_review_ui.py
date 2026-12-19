from playwright.sync_api import sync_playwright
from pathlib import Path
with sync_playwright() as pw:
    browser = pw.chromium.launch(channel="chrome",headless=True)
    page=browser.new_page()
    page.set_default_timeout(3500)
    page.route("**/*",lambda route:route.abort())
    errors=[]
    page.on("pageerror",lambda exc: errors.append(str(exc)))
    page.set_content('<div id="drawer" class="open"><div id="drawerMeta"></div></div><select id="status"></select>')
    page.add_script_tag(content="""
    const config={}, esc=s=>String(s??'').replaceAll('<','&lt;');
    const current={id:1,status:'needs_review',schema_version:'1',images:[{page:1,metadata:{},form_codes:[]}],fields:[],
      field_definitions:[{field_id:'age',label:'Age',form_code:'form',form_path:['form','Age'],data_type:'number'}],
      issues:[{id:2,status:'open',field_id:'age',source_page:1,payload:{candidate_id:9,message:'保留原值',candidate:{field_id:'age',field_label:'Age',instance_id:'scalar',report_pages:[1],current_value:42,proposed_value:56,source_page:1,source_text:'Age 56'}}}], assessments:[]};
    const sent=[];async function openTask(){}async function load(){}async function loadConfig(){}async function saveConfig(){}
    async function api(url,options){sent.push(JSON.parse(options.body))}
    """)
    page.add_script_tag(content=Path('web/review.js').read_text())
    page.evaluate('openTask(1)')
    for button in ['确认此候选并回读','更正','留空并保留已有值']:
        page.get_by_text('Age · 保留原值').click()
        page.locator('#reviewOperator').fill('QA')
        assert '42' in page.inner_text('#reviewPanel') and 'Age 56' in page.inner_text('#reviewPanel')
        page.get_by_text(button,exact=True).click()
        if button=='更正':
            page.locator('#value_2_0').fill("57")
            page.get_by_text('校验、保存并回读').click()
    sent=page.evaluate("sent")
    assert [x["action"] for x in sent]==["confirm","save","leave_blank"]
    assert all(x["operator_id"]=="QA" and x["candidate_id"]==9 and x["expected_value"]==42 and x["source_page"]==1 for x in sent)
    assert sent[1]["fields"][0]["value"]==57
    assert not errors,errors
    print("Chrome: confirm/save/leave_blank passed")
    browser.close()
