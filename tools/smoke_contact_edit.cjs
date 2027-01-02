// Optional desktop regression check. Requires Playwright and a Chromium browser.
// Starts its own loopback server against a temporary database with AI disabled.
const path = require('node:path');
const python = process.env.CRM_TEST_PYTHON || path.resolve(__dirname, '..', 'venv',
    process.platform === 'win32' ? 'Scripts/python.exe' : 'bin/python');
const { chromium } = require('playwright');
const assert = require('node:assert/strict');
const { spawn } = require('node:child_process');
const server = spawn(python, ['-u','-c',`
import tempfile, pathlib, config, uvicorn, socket
with tempfile.TemporaryDirectory() as d:
    config.data_dir = lambda: pathlib.Path(d)
    from app import app
    import asyncio
    from services import upload_queue
    real_process = upload_queue.process_source
    async def slow_file(*args, **kwargs):
        if kwargs.get("source_name") == "second.csv":
            await asyncio.sleep(3)
        return await real_process(*args, **kwargs)
    upload_queue.process_source = slow_file
    sock=socket.socket()
    sock.bind(("127.0.0.1",0))
    print(sock.getsockname()[1])
    uvicorn.Server(uvicorn.Config(app,log_level='error')).run(sockets=[sock])
`],{cwd:path.resolve(__dirname,'..'), stdio:['ignore','pipe','inherit']});
(async()=>{
  let browser;
  try {
    const port = await new Promise((resolve, reject) => {
      server.once('error', reject);
      server.once('exit', () => reject(new Error('CRM server exited during startup')));
      server.stdout.once('data', b => resolve(parseInt(b.toString(), 10)));
    });
    const launch = () => chromium.launch({executablePath:process.env.CRM_TEST_CHROME,headless:true});
    browser = await launch();
    const page=await browser.newPage();
    const errors=[];
    page.on('pageerror',e=>{ errors.push(e.message);console.log('error',e.message) });
    page.setDefaultTimeout(5000);
    const base='http://127.0.0.1:'+port;
    const earlier = await page.request.post(base + '/api/intake', {
      multipart: {
        policy: 'review_first',
        files: { name: 'previous.csv', mimeType: 'text/csv', buffer: Buffer.from('Name,Email\nJon Doe,jon@example.org') },
      },
    });
    assert.ok(earlier.ok());
    await page.goto(base+'/#/extract');
    await page.locator('#importPrevious').click();
    await page.locator('#confirmOk').click();
    await page.locator('#importPrevious').waitFor({state:'hidden'});
    assert.match(await page.locator('#extractResults').innerText(), /1 new/);
    assert.equal(await page.locator('[data-view="staged"]').count(),0);
    const file = {name:'contacts.csv',mimeType:'text/csv',buffer:Buffer.from('First Name,Last Name,Email,Company Name,Mobile,WhatsApp\nAsha,Rao,asha@example.com,Sky Ltd,9876543210,9123456789')};
    await page.locator('#fileInput').setInputFiles(file);
    await page.locator('#extractBtn').click();
    await page.locator('#fileQueue .is-done').waitFor();
    assert.match(await page.locator('#extractResults').innerText(), /1 new/);
    await page.locator('#extractResults button').click();
    const [emails, exportResponse] = await Promise.all([
      page.waitForEvent('download'),
      page.waitForResponse(r => r.url().includes('/api/contacts/export?')),
      page.getByRole('button', { name: 'Export emails only' }).click(),
    ]);
    assert.equal(new URL(exportResponse.url()).searchParams.get('emails_only'), 'true');
    assert.equal(emails.suggestedFilename(), 'emails.xlsx');
    assert.equal(await emails.failure(), null);
    const row=page.locator('#contactsBody tr').first();
    await row.locator('[title="Open profile"]').click();
    await page.locator('#drawer').getByRole('button',{name:'Edit',exact:true}).click();
    await page.locator('#drawerEditForm').waitFor();
    // The original defect cleared the replacement editor after a 240 ms close animation.
    await page.waitForTimeout(350);
    assert.equal(await page.locator('#dF-name').inputValue(),'Asha Rao');
    assert.equal(await page.locator('#dF-whatsapp').inputValue(),'9123456789');
    await page.locator('#dF-city').fill('Pune');
    await page.locator('#drawerEditForm [type="submit"]').click();
    await page.locator('#drawer').waitFor({state:'hidden'});
    await page.reload();
    await row.locator('[title="Edit"]').click();
    assert.equal(await page.locator('#dF-city').inputValue(),'Pune');
    await page.locator('#dF-name').fill('Asha Shah');
    await page.locator('#drawerEditForm [type="submit"]').click();
    await page.getByText('Asha Shah',{exact:true}).first().waitFor();
    await page.reload();
    await row.locator('[title="Open profile"]').click();
    await page.locator('#drawer').getByText('Asha Shah',{exact:true}).first().waitFor();
    await page.goto(base + '/#/extract');
    await page.reload();
    const files = ['first.csv', 'second.csv', 'third.csv'].map((name, i) => ({
      name, mimeType: 'text/csv', buffer: Buffer.from(`Name,Email\nPerson ${i},a${i}@example.org`),
    }));
    await page.locator('#fileInput').setInputFiles(files);
    await page.locator('#extractBtn').click();
    await page.locator('#fileQueue .is-processing').getByText('second.csv').waitFor();
    assert.equal(await page.locator('#fileQueue .is-done').count(), 1);
    assert.equal(await page.locator('#fileQueue .is-queued').count(), 1);
    // Close the entire browser, then start a fresh profile with no stored state.
    await browser.close();
    browser = await launch();
    const reopened = await browser.newPage();
    reopened.setDefaultTimeout(8000);
    reopened.on('pageerror', e => errors.push(e.message));
    await reopened.goto(base);
    await reopened.locator('#overviewExtraction button').click();
    await reopened.locator('#fileQueue .is-done').nth(2).waitFor();
    assert.equal(await reopened.locator('#progressText').innerText(), '3/3');
    assert.equal((await (await reopened.request.get(base + '/api/history')).json()).total, 5);
    assert.equal((await (await reopened.request.get(base + '/api/contacts')).json()).total, 5);
    assert.deepEqual(errors,[]);
    console.log('Browser smoke passed');
  } finally {
    if(browser) await browser.close();
    server.kill();
  }
})().catch(e=>{console.error(e);process.exitCode=1;});
