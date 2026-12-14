const minute = 60_000;
const id = () => crypto.randomUUID().replaceAll("-", "").slice(0, 20);
const norm = s => s.normalize("NFD").replace(/[\u0300-\u036f]/g, "").toLowerCase().replace(/[^a-z0-9]/g, "");
const target = i => i.url || i.theatreId + "." + i.showtimeId;
const nowHere = () => new Intl.DateTimeFormat("sv-SE", { timeZone: "America/Toronto", dateStyle: "short", timeStyle: "medium" }).format(new Date()).replace(" ", "T");
const pendingFor = 48 * 60 * minute;
const help = "🎬 Cineplex Montréal\n\n/watchseat Dune Part Three 2026-12-17\nUse a movie and a future date. Select one, several or all shows, then tap Watch.\n\n/listseats · My screenings\n/unwatchseat · Choose shows to stop\n/watch Movie Title · Ticket sales\n/list · Movies\n/privacy · About your data";
const privacy = "The owner sees your Telegram name and username when you apply. The bot stores your account, access and personal choices to deliver alerts. New requests expire after 48 hours. New members can use /leave to remove their follows. No phone number or Cineplex login is needed.";
const buttons = (...rows) => ({inline_keyboard: rows.map(row => row.map(([text, callback_data]) => ({text, callback_data})))});
const showLabel = i => [i.startsAt?.slice(0, 16).replace("T", " ") || "#" + i.showtimeId,
  i.theatre.replace(/^Cinéma (?:Cineplex (?:Odeon )?)?/, ""), i.format, i.sold && "Sold out"].filter(Boolean).join(" · ");

export function parseSeatCommand(text) {
  const cmd = text.match(/^\/(watchseats?|watch|unwatchseats?|stopseats)(?:@cplxwatcher_bot)?(?:\s+(.+))?$/i);
  if (!cmd) return;
  const verb = cmd[1].toLowerCase(), term = (cmd[2] || "").trim();
  const stop = /^(unwatch|stop)/.test(verb);
  if (/^https?:\/\//i.test(term) && verb === "watchseat") return;
  const suffix = term.match(/(?:^|\s)(\d{4}-\d{2}-\d{2}|today|tomorrow)$/i);
  if (verb === "watch" && !suffix) return;
  const title = suffix ? term.slice(0, suffix.index).trim() : term;
  const today = nowHere().slice(0, 10);
  let date = suffix?.[1].toLowerCase() || "";
  if (date === "today") date = today;
  if (date === "tomorrow") date = new Date(Date.parse(today) + 86400000).toISOString().slice(0, 10);
  if (date && (!Number.isFinite(Date.parse(date)) || new Date(date).toISOString().slice(0,10) !== date)
      || !stop && (!date || !title || date < today) || title.length > 150 || title && !norm(title)) {
    return {error: stop ? "Use /unwatchseat or /unwatchseat Movie Title YYYY-MM-DD." :
      "Use /watchseat Movie Title YYYY-MM-DD with a current or future Montréal date."};
  }
  return {title, date, stop};
}

// One small private pilot. Synchronous SQLite updates serialize decisions and button versions.
// All slow Cineplex work runs outside this object, using only opaque job identifiers.
export class WatchRoom {
  constructor(ctx, env) {
    this.ctx = ctx;
    this.env = env;
    this.sql = ctx.storage.sql;
    this.sql.exec("CREATE TABLE IF NOT EXISTS records (k TEXT PRIMARY KEY, data TEXT, expires INTEGER)");
  }
  get(k) {
    const row = this.sql.exec("SELECT data FROM records WHERE k=? AND expires>?", k, Date.now()).toArray()[0];
    return row && JSON.parse(row.data);
  }
  put(k, value, ttl = 1e14) {
    this.sql.exec("INSERT OR REPLACE INTO records VALUES(?,?,?)", k, JSON.stringify(value), Date.now()+ttl);
  }
  remove(k) { this.sql.exec("DELETE FROM records WHERE k=?", k); }
  all(prefix) {
    return this.sql.exec("SELECT k,data FROM records WHERE k LIKE ? AND expires>?", prefix+":%", Date.now())
      .toArray().map(r => [r.k.slice(prefix.length+1), JSON.parse(r.data)]);
  }
  async api(method, payload) {
    const r = await fetch("https://api.telegram.org/bot"+this.env.TELEGRAM_BOT_TOKEN+"/"+method, {
      method: "POST", headers: {"Content-Type":"application/json"}, body: JSON.stringify(payload),
      signal: AbortSignal.timeout(4000)
    });
    if (!r.ok) throw Error("Telegram "+method+" failed ("+r.status+")");
    return (await r.json()).result;
  }
  async send(chat, text, markup, mid) {
    const out = await this.api(mid ? "editMessageText" : "sendMessage", {
      chat_id: chat, text, message_id: mid, disable_web_page_preview: true,
      reply_markup: markup || (mid ? buttons() : undefined)
    });
    return out.message_id;
  }
  async fetch(request) {
    const input = await request.json();
    this.sql.exec("DELETE FROM records WHERE expires<=?", Date.now());
    // Serialize short Telegram interactions. Never wait here for a workflow to finish.
    return this.ctx.blockConcurrencyWhile(async () => {
      try {
        if (input.type === "scan") await this.tick();
        else if (input.type === "runner") return Response.json(await this.runner(input.body));
        else {
          const key = "update:"+input.updateId;
          if (!this.get(key)) {
            const legacyList = await this.handle(input);
            this.put(key, true, 24*60*minute);
            if (legacyList === "legacyList") return Response.json({accepted:true,legacyList:true});
          }
        }
        return Response.json({accepted:true});
      } catch (error) {
        console.error("Private watcher", input.type, error.name, error.message?.startsWith("Telegram ") ? error.message : "operation failed");
        return new Response("Unavailable", {status:503});
      }
    });
  }
  async notice(chat, text, generation) {
    const key = "notice:"+chat;
    this.put(key, {text,generation}, 48*60*minute);
    try {
      await this.send(chat, text);
      this.remove(key);
    } catch (e) { console.error("Delivery pending", e.name); }
  }
  async requestCard(owner, chat, p) {
    await this.send(owner, "Access request · "+p.name+"\nReference "+p.generation.slice(0,6)+"\nApprove this person?",
      buttons([["Approve","allow:"+p.generation],["Decline","deny:"+p.generation]]));
  }
  async handle(input) {
    const {chat, owner, legacy, text, callback, mid, name, existing, key} = input;
    const pk = "user:"+chat;
    let p = this.get(pk);
    const cmd = text?.trim().replace(/@cplxwatcher_bot(?=\s|$)/i,"").replace(/^\/\w+/,s=>s.toLowerCase()) || "";
    const [op, ref, choice] = (callback || "").split(":");
    if (legacy && !p) {
      p = {state:"active", generation:id(), legacy:true, key};
      this.put(pk, p);
    }
    if (cmd === "/privacy") return this.send(chat, privacy);
    if (owner && (cmd === "/requests" || cmd === "/members")) {
      const state = cmd === "/requests" ? "pending" : "active";
      const users = this.all("user").filter(([,u]) => u.state === state && !u.legacy);
      if (!users.length) return this.send(chat, "No "+state+" members.");
      for (const [who, user] of users.slice(0,5)) {
        if (state === "pending") await this.requestCard(chat, who, user);
        else await this.send(chat, user.name+" · approved", buttons([["Revoke…","revoke:"+user.generation]]));
      }
      return;
    }
    if (owner && ["allow","deny","revoke","confirm"].includes(op)) {
      const expected = ["allow","deny"].includes(op) ? "pending" : "active";
      const entry = this.all("user").find(([,u]) => !u.legacy && u.generation === ref && u.state === expected);
      if (!entry) return this.send(chat,"That request has expired or was already handled.");
      const [who,u] = entry;
      if (op === "revoke") return this.send(chat, "Remove "+u.name+" and all their alerts?", buttons([["Confirm removal","confirm:"+ref],["Cancel","dismiss"]]),mid);
      const approve = op === "allow";
      if (approve && this.all("user").filter(([,v]) => !v.legacy && v.state === "active").length >= 3)
        return this.send(chat, "The pilot already has three newly approved members. Use /members.");
      const state = approve ? "active" : op === "deny" ? "declined" : "revoked";
      const generation = id();
      this.put("user:"+who, {state,generation,...(approve ? {name:u.name} : {})}, approve ? undefined : 7*24*60*minute);
      this.clear(who);
      await this.notice(who, approve ? "You’re approved!\n\n"+help : state==="declined" ?
        "Your request was declined. You may reapply in seven days." : "Your access has ended.", generation);
      return this.send(chat, u.name+" · "+state+(this.get("notice:"+who) ? ". Notice pending." : ". Notice sent."),undefined,mid);
    }
    if (op === "dismiss") return this.send(chat,"Cancelled.",undefined,mid);
    if (p?.state !== "active") {
      if (p?.state === "pending" && cmd === "/cancel") {
        this.remove(pk);
        return this.send(chat,"Request withdrawn.");
      }
      if (p) return this.send(chat, p.state === "pending" ? "Your request is waiting for approval. /cancel withdraws it." : "Access unavailable. Try again after seven days.");
      if (op === "join") {
        if (this.all("user").filter(([,v]) => v.state==="pending").length >= 20)
          return this.send(chat,"The request queue is full. Please try later.");
        p = {state:"pending",name,generation:id()};
        this.put(pk,p,pendingFor);
        try {
          await this.requestCard(input.admin, chat, p);
        } catch (error) {
          this.remove(pk);
          throw error;
        }
        return this.send(chat, "Request sent. I’ll let you know when the owner decides.", undefined,mid);
      }
      return this.send(chat, "Join Cineplex Watcher for Montréal.\n\n"+privacy,
        buttons([["Request access","join"],["Cancel","dismiss"]]));
    }
    if (cmd === "/leave" && !p.legacy)
      return this.send(chat,"Remove your membership and all your watches?",buttons([["Leave","leave:"+p.generation],["Cancel","dismiss"]]));
    if (op === "leave" && ref === p.generation && !p.legacy) {
      this.clear(chat);
      this.remove(pk);
      return this.send(chat,"Membership ended.",undefined,mid);
    }
    if (op === "pick") return this.click(chat,p,ref,choice,mid);
    if (callback) return this.send(chat, "Use the latest menu.");
    if (["/start","/status","/help"].includes(cmd))
      return this.send(chat, help+(owner ? "\n/requests · Access requests\n/members · Manage members" : ""));
    const mine = this.follows(chat);
    if (cmd === "/listseats" && legacy && !mine.some(f=>!f.url)) return "legacyList";
    const shows = [...(existing || []), ...mine.filter(f=>!f.url)];
    const search = parseSeatCommand(cmd);
    if (search?.error) return this.send(chat,search.error);
    if (cmd === "/listseats" || search?.stop) {
      const items = shows.filter(i=>!search || (norm(i.name).includes(norm(search.title)) && i.startsAt.startsWith(search.date)));
      if (!items.length) return this.send(chat,"No matching screenings. Try /watchseat Movie Title YYYY-MM-DD.");
      return this.menu(chat, {items,stop:true,heading:"Your screenings · choose any to stop following",key,expires:Date.now()+15*minute,chosen:[],page:0});
    }
    if (search) return this.lookup(chat,p,search,shows.map(target));
    if (!legacy) {
      const films = mine.filter(f=>f.url);
      if (cmd === "/list" || cmd === "/state")
        return this.send(chat, "Your sale alerts\n"+(films.map(f=>f.name).join("\n") || "No pending movies.")+"\n/listseats · Your screenings");
      const ticket = cmd.match(/^\/watch\s+(.{1,150})$/i);
      if (ticket) return this.lookup(chat,p,{title:ticket[1]},[]);
      const stop = cmd.match(/^\/(?:stop|stopwatch)\s+(.{1,150})$/i);
      if (stop) {
        const matches = films.filter(f=>norm(f.name).includes(norm(stop[1])));
        if (!matches.length) return this.send(chat,"No matching movies. Try /list.");
        return this.menu(chat,{items:matches,stop:true,heading:"Choose movie alerts to stop",expires:Date.now()+15*minute,chosen:[],page:0});
      }
    }
    return this.send(chat,help);
  }
  clear(chat) {
    for (const [k,f] of this.all("follow")) if (f.chat===chat) this.remove("follow:"+k);
    for (const k of ["notice","menu","search"]) this.remove(k+":"+chat);
  }
  follows(chat) {
    return this.all("follow").map(([,f])=>f).filter(f=>f.chat===chat && (f.url || f.startsAt>nowHere()));
  }
  async menu(chat, m, mid) {
    const n = m.items.length, pages = Math.ceil(n/7), token = id();
    const btn = (name,action) => [name,"pick:"+token+":"+action];
    const lines = [m.heading, m.chosen.length+" of "+n+" selected · page "+(m.page+1)+"/"+pages];
    const rows = [];
    for (let i=m.page*7;i<Math.min(n,(m.page+1)*7);i++) {
      const item = m.items[i], label = item.url ? item.name : showLabel(item);
      const status = item.error ? " · "+item.error : item.available ? " · "+item.available.length+" matching seats" : "";
      lines.push((i+1)+". "+(m.stop && !item.url ? item.name+" · " : "")+label+status);
      rows.push([btn((m.chosen.includes(i)?"✅ ":"◻️ ")+(i+1)+". "+label,i)]);
    }
    if (pages>1) rows.push([m.page && btn("‹ Previous","back"),m.page<pages-1 && btn("Next ›","next")].filter(Boolean));
    if (n>1) rows.push([m.chosen.length===n ? btn("Clear selection","clear") : btn("Select all "+n,"all")]);
    const save = (m.stop ? "Stop following " : "Watch ")+m.chosen.length;
    rows.push([m.chosen.length && btn(save,"save"),btn("Cancel","cancel")].filter(Boolean));
    lines.push(pages>1 ? "Tap to select or deselect. Select all includes every page." : "Select shows, then confirm below.");
    const msg = await this.send(chat,lines.join("\n"),buttons(...rows),mid);
    this.put("menu:"+chat,{...m,token,mid:msg},m.expires-Date.now());
  }
  async click(chat,p,token,choice,mid) {
    const k="menu:"+chat, m=this.get(k);
    if (!m || m.token!==token || m.mid!==mid) return this.send(chat,"Use the latest menu or repeat your search.");
    const picked = new Set(m.chosen);
    if (choice==="cancel" || choice==="save") {
      this.remove(k);
      if (choice==="cancel" || !picked.size) return this.send(chat,"Cancelled. No watches changed.",undefined,mid);
      const items=m.items.filter((_,i)=>picked.has(i));
      const legacy = items.filter(i=>i.legacy);
      const mine=this.follows(chat);
      if (!m.stop && !p.legacy && new Set([...mine.filter(f=>!f.url),...items].map(i=>i.filmId+"."+i.startsAt.slice(0,10))).size>5)
        return this.send(chat,"You can follow five movie dates. Use /unwatchseat first.",undefined,mid);
      let changed=0;
      for (const item of items.filter(i=>!i.legacy)) {
        const fk="follow:"+chat+":"+target(item);
        if (m.stop) {
          if (this.get(fk)?.generation === item.generation) { this.remove(fk); changed++; }
        } else if (!this.get(fk) && item.startsAt>nowHere()) {
          this.put(fk,{...item,chat,generation:id(),seen:[]});
          changed++;
        }
      }
      let text=(m.stop?"Stopped following ":"Started watching ")+changed+" of "+(items.length-legacy.length)+" selections.";
      if (legacy.length) {
        if (!changed) text="";
        try {
          await this.dispatch("unfollow_batch",id(),{items:legacy.map(({theatreId,showtimeId})=>({theatreId,showtimeId}))},m.key);
          text+="\nRemoving "+legacy.length+" earlier watches. I’ll confirm once saved.";
        } catch(e) {
          console.error("Legacy removal dispatch failed",e.name);
          text+="\nCould not queue removal of "+legacy.length+" earlier watches. Retry /unwatchseat.";
        }
      }
      if (!m.stop) text+="\nI check E9–17 and F14–23 through I14–23 about every five minutes.";
      return this.send(chat,text.trim()+"\n/listseats · /unwatchseat · /list",undefined,mid);
    }
    if (choice==="all") m.chosen=m.items.map((_,i)=>i);
    else if (choice==="clear") m.chosen=[];
    else if (choice==="back" || choice==="next") m.page+=choice==="next"?1:-1;
    else if (/^\d+$/.test(choice) && +choice<m.items.length) {
      if (picked.has(+choice)) picked.delete(+choice); else picked.add(+choice);
      m.chosen=[...picked];
    } else return;
    if (m.page>=0 && m.page*7<m.items.length) await this.menu(chat,m,mid);
  }
  async dispatch(operation, requestId, payload={}, recipientKey="") {
    const privateScan=operation==="private";
    const wf=privateScan?"private-watches.yml":"check-seat-watches.yml";
    const r=await fetch("https://api.github.com/repos/"+this.env.GITHUB_REPOSITORY+"/actions/workflows/"+wf+"/dispatches",{
      method:"POST", headers:{authorization:"Bearer "+this.env.GITHUB_ACTIONS_TOKEN,"content-type":"application/json","user-agent":"CineplexTicketWatcher"},
      body:JSON.stringify({ref:"main",inputs:privateScan?{request_id:requestId}:
        {operation,request_id:requestId,payload:JSON.stringify(payload),recipient_key:recipientKey}}),
      signal:AbortSignal.timeout(7000)
    });
    if (!r.ok) throw Error("Workflow dispatch failed "+r.status);
    console.log(JSON.stringify({event:"watch_dispatched",operation,requestId}));
  }
  async launch(job) {
    const jobId=id();
    this.put("job:"+jobId,{...job,started:Date.now()},15*minute);
    try { await this.dispatch("private", jobId); }
    catch(e) { this.remove("job:"+jobId); throw e; }
    return jobId;
  }
  async lookup(chat,p,search,exclude) {
    const k="search:"+chat;
    if (this.get(k)) return this.send(chat,"Your previous search is running. Try again in a moment.");
    let jobId;
    try {
      jobId=await this.launch({chat,generation:p.generation,exclude,task:{kind:"lookup",...search}});
    } catch(e) {
      console.error("Could not dispatch showtime search",e.name);
      return this.send(chat,"Unable to start this search. Please retry.");
    }
    this.remove("menu:"+chat);
    this.put(k,jobId,14*minute);
    await this.send(chat,"Checking Cineplex for "+search.title+(search.date?" · "+search.date:"")+" in Montréal…");
  }
  async runner(body) {
    const key="job:"+body.job, job=this.get(key);
    if (!job) return {accepted:true,task:null};
    if (body.operation==="claim") {
      if (job.task.lease) return {accepted:true,task:null};
      job.task.lease=crypto.randomUUID();
      this.put(key,job,10*minute);
      return {accepted:true,task:job.task};
    }
    if (body.operation!=="finish" || !job.task.lease || job.task.lease!==body.lease) return {accepted:false};
    if (job.task.kind==="lookup") {
      const p=this.get("user:"+job.chat);
      if (p?.generation===job.generation && p.state==="active" && this.get("search:"+job.chat)===body.job) {
        await this.result(job,body.result,p);
        this.remove("search:"+job.chat);
      }
    } else {
      if (this.get("scan")!==body.job) return {accepted:false};
      if (!body.result.results || body.result.results.length!==job.targets.length) throw Error("Incomplete private observations");
      for (const [idx,t] of job.targets.entries()) {
        const obs=body.result.results[idx];
        if (obs.selected) this.put("layout:"+t.key,obs.selected,24*60*minute);
        for (const [ref,generation] of t.follows) {
          const fk="follow:"+ref,f=this.get(fk);
          if (!f || generation!==f.generation) continue;
          if (obs.completed) { this.remove(fk); continue; }
          if (obs.error) { f.error=obs.error; this.put(fk,f); continue; }
          delete f.error;
          f.checked=Date.now();
          if (f.url) f.sale=obs.sale;
          else f.available=obs.available;
          this.put(fk,f);
        }
      }
      this.remove("scan");
      await this.deliver(body.paused);
    }
    this.remove(key);
    return {accepted:true};
  }
  async result(job,res,p) {
    const chat=job.chat;
    if (res.text || res.error) return this.send(chat,res.text || res.error);
    if (res.movie) {
      const {name,url,hasShowtimes}=res.movie;
      if (hasShowtimes) return this.send(chat,"Tickets are on sale in Montréal for "+name+".\n/watchseat "+name+" YYYY-MM-DD");
      const k="follow:"+chat+":"+url;
      if (this.get(k)) return this.send(chat,"Already watching "+name+".");
      if (this.follows(chat).filter(f=>f.url).length>=5) return this.send(chat,"Five pending movies already. Use /stop Movie Title.");
      this.put(k,{chat,name,url,generation:id()});
      return this.send(chat,"Watching "+name+" for Montréal ticket sales. Use /list to check.");
    }
    const items=res.items.filter(item=>!job.exclude.includes(target(item)) && !this.get("follow:"+chat+":"+target(item)));
    const heading="🎬 "+res.name+" · Montréal · "+job.task.date;
    const warning=res.failed.length?"\nIncomplete results. Couldn’t check "+res.failed.join(", ")+".":"";
    items.sort((a,b)=>a.theatre.localeCompare(b.theatre) || a.startsAt.localeCompare(b.startsAt));
    if (!items.length) return this.send(chat,heading+(res.items.length?"\nYou follow all the shows found.":res.failed.length?"":"\nNo future reserved-seat screenings found.")+warning);
    return this.menu(chat,{heading:heading+warning+"\nWhich shows should I watch?",items:items.map(i=>({...i,name:res.name})),
      chosen:[],page:0,expires:Date.now()+15*minute});
  }
  async deliver(paused=[]) {
    // Update each recipient independently. Unsent openings stay eligible while still available.
    let sent=0;
    for (const [ref,f] of this.all("follow").sort(([,a],[,b])=>(a.attempt||0)-(b.attempt||0))) {
      const user = this.get("user:"+f.chat);
      if (sent>=5 || f.error || user?.state!=="active" || paused.includes(user.key)) continue;
      const fk="follow:"+ref;
      if (f.url && !f.sale || !f.url && (!f.available || f.startsAt<=nowHere())) continue;
      const newSeats=f.url?[]:f.available.filter(s=>!f.seen.includes(s));
      if (!f.url && !newSeats.length) { f.seen=f.available; this.put(fk,f); continue; }
      sent++;
      f.attempt=Date.now();
      this.put(fk,f);
      try {
        const text=f.url?"🎬 Tickets on sale in Montréal · "+f.name+"\n"+f.url+"\n/watchseat "+f.name+" YYYY-MM-DD":
          "🪑 "+f.name+" · "+showLabel({...f,sold:false})+"\n"+newSeats.join(", ")+
          "\nhttps://www.cineplex.com/ticketing/preview?theatreId="+f.theatreId+"&showtimeId="+f.showtimeId+"\n/unwatchseat";
        await this.send(f.chat,text);
        if (f.url) this.remove(fk);
        else { f.seen=f.available; this.put(fk,f); }
      } catch (e) { console.error("Private alert pending",e.name); }
    }
  }
  async tick() {
    const expired = this.all("search").filter(([,job])=>{
      const pending=this.get("job:"+job);
      return !pending || Date.now()-pending.started>=5*minute;
    });
    for (const [chat,job] of expired.slice(0,2)) {
      this.remove("search:"+chat);
      this.remove("job:"+job);
      const p=this.get("user:"+chat);
      if (p?.state==="active") await this.notice(chat,"The Cineplex search timed out. Please repeat your command.",p.generation);
    }
    for (const [chat,n] of this.all("notice").slice(0,2)) {
      if (this.get("user:"+chat)?.generation===n.generation) await this.notice(chat,n.text,n.generation);
      else this.remove("notice:"+chat);
    }
    if (this.get("scan")) return;
    const targets=new Map();
    for (const [ref,f] of this.all("follow")) {
      if (this.get("user:"+f.chat)?.state!=="active") continue;
      if (!f.url && f.startsAt<=nowHere()) { this.remove("follow:"+ref); continue; }
      if (f.url && Date.now()-f.checked<29*minute && !f.sale) continue;
      const key=target(f);
      if (!targets.has(key)) targets.set(key,{key,follows:[],item:f.url?{url:f.url}:
        {theatreId:f.theatreId,showtimeId:f.showtimeId,selected:this.get("layout:"+key)}});
      targets.get(key).follows.push([ref,f.generation]);
    }
    if (!targets.size) return;
    const list=[...targets.values()];
    const jobId=await this.launch({targets:list.map(({key,follows})=>({key,follows})),
      task:{kind:"scan",items:list.map(t=>t.item)}});
    this.put("scan",jobId,10*minute);
  }
}
