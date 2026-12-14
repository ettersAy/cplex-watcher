import assert from "node:assert/strict";
import test from "node:test";
import { WatchRoom, parseSeatCommand } from "./personal.mjs";

// Supplementary offline checks. Only the storage and network boundaries are replaced.
function pilot() {
  const room = Object.create(WatchRoom.prototype);
  const data = new Map(), messages = [], dispatches = [];
  room.put = (key, value, ttl = Infinity) => data.set(key, {value:structuredClone(value), expires:Date.now()+ttl});
  room.get = key => data.get(key)?.expires > Date.now() ? structuredClone(data.get(key).value) : undefined;
  room.remove = key => data.delete(key);
  room.all = prefix => [...data.keys()].filter(k=>k.startsWith(prefix+":") && room.get(k))
    .map(k=>[k.slice(prefix.length+1),room.get(k)]);
  room.send = async (chat,text,markup,mid) => {
    messages.push({chat,text,markup});
    return mid || messages.length;
  };
  room.dispatch = async (...args) => dispatches.push(args);
  const send = (chat,text,callback,mid) => room.handle({
    chat, text, callback, mid, owner:chat==="1",legacy:chat==="1",admin:"1",name:"Applicant"
  });
  return {room,messages,dispatches,send};
}

test("preserves undated ticket commands and links, validates seat dates",()=>{
  assert.equal(parseSeatCommand("/watch Dune"),undefined);
  assert.equal(parseSeatCommand("/watchseat https://www.cineplex.com/ticketing/preview"),undefined);
  assert.ok(parseSeatCommand("/watchseat Dune 2099-02-30").error);
  assert.equal(parseSeatCommand("/watchseat Dune 2099-02-20").date,"2099-02-20");
  assert.equal(parseSeatCommand("/stopseats Shrek 5").title,"Shrek 5");
  assert.ok(parseSeatCommand("/unwatchseat").stop);
});

test("only the owner can decide an active request once",async()=>{
  const {room,messages,send,dispatches}=pilot();
  await send("2","/watchseat Dune 2099-01-01");
  assert.equal(dispatches.length,0);
  assert.equal(messages.at(-1).markup.inline_keyboard[0][0].text,"Request access");
  await send("2","","join",1);
  const ref=room.get("user:2").generation;
  await send("3","","allow:"+ref,2);
  assert.equal(room.get("user:2").state,"pending");
  await send("1","","allow:"+ref,2);
  assert.equal(room.get("user:2").state,"active");
  await send("1","","deny:"+ref,2);
  assert.equal(room.get("user:2").state,"active");
  await send("2","/leave");
  await send("2","","leave:"+room.get("user:2").generation,3);
  assert.equal(room.get("user:2"),undefined);
});

const items=Array.from({length:9},(_,i)=>({name:"Movie",filmId:"12",theatre:"Forum",theatreId:"1",
  showtimeId:String(i+100),startsAt:"2099-01-01T18:00:00",format:"IMAX",sold:i===0}));

test("opaque single-use lookup, multi-page selection, partial and full personal cancellation",async()=>{
  const {room,send,dispatches,messages}=pilot();
  room.put("user:2",{state:"active",generation:"member"});
  await send("2","/watchseat Movie 2099-01-01");
  const [op,job]=dispatches[0];
  assert.equal(op,"private");
  const {task}=await room.runner({job,operation:"claim"});
  assert.equal(task.chat,undefined);
  assert.equal((await room.runner({job,operation:"claim"})).task,null);
  assert.equal((await room.runner({job,operation:"finish",lease:"wrong"})).accepted,false);
  await room.runner({job,operation:"finish",lease:task.lease,result:{items,name:"Movie",failed:[]}});
  const menu=()=>room.get("menu:2");
  const click=(choice,m=menu(),chat="2")=>send(chat,"","pick:"+m.token+":"+choice,m.mid);
  assert.match(messages.at(-1).text,/Sold out/);
  const old=menu();
  await click("0");
  await click("save",old);
  assert.equal(room.follows("2").length,0);
  await click("next");
  await click("8");
  await click("save");
  assert.deepEqual(room.follows("2").map(f=>f.showtimeId),["100","108"]);
  await send("2","/unwatchseat Movie 2099-01-01");
  await click("0");
  await click("save");
  assert.equal(room.follows("2").length,1);
  await send("2","/unwatchseat");
  await click("all");
  await click("save");
  assert.equal(room.follows("2").length,0);
  await room.menu("2",{items,chosen:[],page:0,expires:Date.now()+100000,heading:"Watch"});
  await click("all");
  assert.equal(menu().chosen.length,9);
  await click("cancel");
  assert.equal(room.follows("2").length,0);
});

test("shared scan, unsubscribe during scan, no repeat or cross-chat delivery",async()=>{
  const {room,dispatches,messages}=pilot();
  for(const chat of ["2","3"]){
    room.put("user:"+chat,{state:"active",generation:chat});
    room.put("follow:"+chat+":1.100",{...items[0],chat,generation:"a",seen:[]});
  }
  async function check(leave=false) {
    await room.tick();
    const job=dispatches.at(-1)[1];
    const {task}=await room.runner({job,operation:"claim"});
    assert.equal(task.items.length,1);
    if(leave) room.clear("3");
    await room.runner({job,operation:"finish",lease:task.lease,result:{results:[{available:["E11"]}]}});
  }
  await check(true);
  await check();
  assert.equal(messages.length,1);
  assert.equal(messages[0].chat,"2");
  assert.match(messages[0].text,/E11/);
});
