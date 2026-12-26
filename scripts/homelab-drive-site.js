addEventListener('fetch',event=>event.respondWith(page(event.request)))
function page(request) {
 const path=new URL(request.url).pathname
 if(!['/','/privacy','/privacy/'].includes(path))return new Response('Not found',{status:404})
 const privacy=path!='/'
 const title=privacy?'Privacy policy':'Homelab Drive Backup'
 return new Response(`<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>${title}</title>
 <style>body{margin:8vh auto;padding:0 24px;max-width:620px;font:18px/1.6 system-ui;color:#172c35;background:#fafbf8}h1{font-size:clamp(34px,6vw,48px);line-height:1.1;letter-spacing:-.04em}h2{font-size:21px;margin:1.5em 0 0}p{margin:.5em 0 1em}a,small{color:#176550}footer{margin-top:42px;padding-top:20px;border-top:1px solid #cdd8d2}</style>
 <small>${privacy?'<a href="/">Homelab Drive Backup</a>':'Personal backup utility'}</small><h1>${title}</h1>
 ${privacy?`<p>Homelab Drive Backup is for the operator’s personal use. It encrypts selected files locally before sending them to Google Drive through rclone.</p>
 <h2>Google account access</h2><p>The app requests the drive.file permission to create, read and manage files it creates or that you explicitly share with it. It checks available storage and uses file metadata and encrypted file contents to verify backups and test recovery.</p>
 <h2>Storage and retention</h2><p>Google Drive stores encrypted backups until the owner removes them. The operator keeps local copies, access tokens and recovery credentials in private storage. The app does not sell Google user data, use it for advertising or share it for unrelated purposes.</p>
 <h2>Removing access</h2><p>Revoke access in <a href="https://myaccount.google.com/connections">Google Account connections</a>. Revocation leaves existing backups in place. The owner can delete stored copies separately.</p>
 <h2>This website</h2><p>Cloudflare serves these pages and processes request information such as IP addresses. These pages use no analytics or sign-in forms. For questions, use the support contact shown on the Google consent screen.</p>`:`<p>This personal utility saves an encrypted copy of selected files to the owner’s Google Drive. It checks the uploaded files and restores a sample to confirm the backup can be read.</p>
 <h2>Why Google Drive?</h2><p>Drive keeps a recovery copy away from the original computer. The utility requests access only to files it creates or that the owner explicitly shares with it.</p>
 <p>The owner starts setup on their own computer. This site has no public registration or file uploads.</p>`}
 <footer><a href="${privacy?'/':'/privacy'}">${privacy?'Back to overview':'Privacy policy'}</a></footer></html>`,{headers:{'Content-Type':'text/html; charset=utf-8','Content-Security-Policy':"default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'",'X-Content-Type-Options':'nosniff'}})
}
