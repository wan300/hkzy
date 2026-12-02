CREATE TABLE IF NOT EXISTS sales_ledger (
 contract_no TEXT PRIMARY KEY, sign_date TEXT NOT NULL, fiscal_year INTEGER NOT NULL,
 seller TEXT, dept_l1 TEXT, business_unit TEXT, province TEXT, industry_category TEXT,
 industry TEXT, product_line TEXT, product_model TEXT, end_customer TEXT, quantity INTEGER,
 contract_amount REAL, recognized_revenue REAL, received_payment REAL, receivable_amount REAL,
 quarter INTEGER, month INTEGER
);
CREATE TABLE IF NOT EXISTS business_goals (
 business_unit TEXT, fiscal_year INTEGER, commercial_target REAL, solution_target REAL,
 baseline_target REAL, as_of_date TEXT, PRIMARY KEY (business_unit,fiscal_year)
);
CREATE TABLE IF NOT EXISTS ppl_projects (
 opportunity_no TEXT PRIMARY KEY, project_name TEXT, business_unit TEXT, industry_category TEXT,
 industry_sub TEXT, sales_owner TEXT, end_customer TEXT, product_type TEXT, product_model TEXT,
 quantity INTEGER, amount REAL, amount_excl_tax REAL, expected_close_month TEXT, competition_risk TEXT,
 signing_risk TEXT, delivery_risk TEXT, risk_level TEXT, stage TEXT, is_scheduled INTEGER, progress_note TEXT
);
CREATE VIEW IF NOT EXISTS report_attainment AS
 SELECT g.*,ROUND(COALESCE(SUM(s.recognized_revenue),0),2) AS recognized_revenue FROM business_goals g
 LEFT JOIN sales_ledger s USING (business_unit,fiscal_year) GROUP BY g.business_unit,g.fiscal_year;
CREATE VIEW IF NOT EXISTS report_units AS SELECT * FROM report_attainment;
CREATE VIEW IF NOT EXISTS report_products AS SELECT fiscal_year,month,quarter,business_unit,product_line,product_model,
 quantity,contract_amount,recognized_revenue FROM sales_ledger;
CREATE VIEW IF NOT EXISTS report_solution AS SELECT * FROM report_products WHERE product_line='商业解决方案';
CREATE VIEW IF NOT EXISTS report_industry AS SELECT fiscal_year,month,quarter,business_unit,industry_category,
 industry,recognized_revenue,contract_amount FROM sales_ledger;
CREATE TABLE IF NOT EXISTS qa_sessions (
 id TEXT PRIMARY KEY, title TEXT NOT NULL,is_pinned INTEGER DEFAULT 0,
 user_name TEXT DEFAULT '管理员',created_at TEXT NOT NULL,updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS qa_messages (
 id TEXT PRIMARY KEY,session_id TEXT NOT NULL REFERENCES qa_sessions(id) ON DELETE CASCADE,
 role TEXT NOT NULL, content TEXT NOT NULL,reply_to TEXT UNIQUE REFERENCES qa_messages(id) ON DELETE CASCADE,
 result_json TEXT,created_at TEXT NOT NULL,version INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS session_messages ON qa_messages(session_id);
CREATE TABLE IF NOT EXISTS qa_favorites(question_text TEXT,created_at TEXT NOT NULL,owner TEXT NOT NULL,PRIMARY KEY(owner,question_text));
CREATE TABLE IF NOT EXISTS qa_query_stats(normalized_question TEXT,display_question TEXT,ask_count INTEGER,last_asked_at TEXT,owner TEXT NOT NULL,PRIMARY KEY(owner,normalized_question));
CREATE TABLE IF NOT EXISTS qa_feedbacks(id TEXT PRIMARY KEY,message_id TEXT REFERENCES qa_messages(id) ON DELETE SET NULL,
 user_name TEXT,question TEXT,ai_reply_snapshot TEXT,sql_snapshot TEXT,reason TEXT,status TEXT,remark TEXT,created_at TEXT,updated_at TEXT);
CREATE TABLE IF NOT EXISTS app_configs(config_key TEXT PRIMARY KEY,config_value_json TEXT,updated_at TEXT);
CREATE TABLE IF NOT EXISTS llm_models(id TEXT PRIMARY KEY,name TEXT UNIQUE,base_url TEXT,api_key_encrypted TEXT,
 model_name TEXT,is_default INTEGER,is_active INTEGER,created_at TEXT);
CREATE UNIQUE INDEX IF NOT EXISTS active_model ON llm_models(is_active) WHERE is_active=1;

CREATE TABLE IF NOT EXISTS qa_requests(id TEXT, session_id TEXT, canceled INTEGER DEFAULT 0, request_hash TEXT, attempt TEXT, expires_at REAL, owner TEXT NOT NULL, PRIMARY KEY(owner,id));
CREATE TABLE IF NOT EXISTS qa_examples(question TEXT NOT NULL, sql TEXT NOT NULL, logic TEXT NOT NULL, scope TEXT NOT NULL, basis INTEGER, PRIMARY KEY(question,scope));
CREATE TABLE IF NOT EXISTS qa_access(hash TEXT PRIMARY KEY, kind TEXT NOT NULL, subject TEXT NOT NULL, role TEXT NOT NULL, expires INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS qa_access_expiry ON qa_access(expires);
CREATE TABLE IF NOT EXISTS qa_publications(feedback_id TEXT, author TEXT, approver TEXT, sql TEXT, logic TEXT, approved_at TEXT);
CREATE TABLE IF NOT EXISTS qa_proposals(
 feedback_id TEXT PRIMARY KEY REFERENCES qa_feedbacks(id) ON DELETE CASCADE,
 author TEXT NOT NULL, sql TEXT NOT NULL, logic TEXT NOT NULL, category TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS qa_terms(term TEXT PRIMARY KEY, meaning TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS qa_pins(question TEXT, scope TEXT, headline TEXT, saved_at TEXT, owner TEXT NOT NULL, PRIMARY KEY(owner,question,scope));

CREATE TABLE IF NOT EXISTS qa_scopes(session_id TEXT PRIMARY KEY REFERENCES qa_sessions(id) ON DELETE CASCADE, scope TEXT NOT NULL);
