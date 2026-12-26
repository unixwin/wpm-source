import {Parser,Lexer,Evaluator,data} from '@actions/expressions';
import fs from 'node:fs';
const dict = obj => typeof obj === 'string' ? new data.StringData(obj) :
 new data.Dictionary(...Object.entries(obj).map(([key,v])=>({key,value:dict(v)})));
const [condition, cases] = JSON.parse(fs.readFileSync(0,'utf8'));
const ast=new Parser(new Lexer(condition).lex().tokens,['github','needs','inputs'],[]).parse();
console.log(JSON.stringify(cases.map(c=>new Evaluator(ast,dict(c)).evaluate().coerceString())));
