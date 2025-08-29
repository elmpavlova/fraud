import os
import pandas as pd
import shutil
from sqlalchemy import create_engine
import datetime

import psycopg2
import json

with open("cred.json", 'r') as f:
    cred = json.load(f)

conn = psycopg2.connect(**cred)

cursor = conn.cursor()

cursor.execute('set search_path to hmw14') 

url = f"postgresql://{cred['user']}:{cred['password']}@{cred['host']}:{cred['port']}/{cred['database']}"
engine = create_engine(url)

def passport2sql(path):
    df = pd.read_excel(path)
    df.to_sql(name="stg_passport_blacklist", con=engine, schema="hmw14", if_exists="append", index=False)
    shutil.move(path, f"archive/{os.path.basename(path)}.backup")

def terminals2sql(path):
    df = pd.read_excel(path)
    df.to_sql(name="stg_terminals", con=engine, schema="hmw14", if_exists="append", index=False)
    shutil.move(path, f"archive/{os.path.basename(path)}.backup")

def transaction2sql(path):
    df = pd.read_csv(path, sep=";")
    df.to_sql(name="stg_transactions", con=engine, schema="hmw14", if_exists="append", index=False)
    shutil.move(path, f"archive/{os.path.basename(path)}.backup")

def create_tables(path):
    with open (path, "r", encoding="utf-8") as f:
        sql_script = f.read()
    cursor.execute(sql_script)
    conn.commit()

passport2sql(r'data/passport_blacklist_03032021.xlsx')
terminals2sql(r'data/terminals_03032021.xlsx')
transaction2sql(r'data/transactions_03032021.txt')

create_tables(r'sql_scripts/create_tables.sql')

def update_facts():
    cursor.execute("""
        insert into dwh_fact_passport_blacklist(date, passport)
        select 
            date, 
            passport 
        from stg_passport_blacklist;
""")
    
    cursor.execute(""" 
        insert into dwh_fact_transactions (
            transaction_id,
            transaction_date,
            amount,
            card_num,
            oper_type,
            oper_result,
            terminal
    )
        select
            transaction_id,
            transaction_date::timestamp,
            replace(amount, ',','.')::numeric,
            replace(card_num,' ',''),
            oper_type,
            oper_result,
            terminal
        from stg_transactions;
""")
    conn.commit()

    cursor.execute(""" 
        update dwh_dim_cards
        set card_num = replace(card_num, ' ', '')
        where card_num like '%%';
""")
    conn.commit()

update_facts()


def rep_fraud(conn, date):  
    load_dt = datetime.datetime.strptime(date, '%d%m%Y').date()
    with conn:
        cursor = conn.cursor()

    cursor.execute("""
            CREATE TABLE if not exists rep_fraud(
            event_dt date,
            passport varchar(32),
            fio varchar(128),
            phone varchar(128),
            event_type varchar(128),
            report_dt timestamp default current_timestamp
        );
    """)
    # удаляет все записи из БД на дату инкремента, чтобы не было дублей
    cursor.execute('''
            DELETE FROM rep_fraud
            WHERE event_dt = %s;
        ''', (load_dt,))
    
    #Совершение операции при просроченном или заблокированном паспорте
    cursor.execute("""
        INSERT INTO rep_fraud(
            event_dt,
            passport,
            fio,
            phone,
            event_type)
        SELECT distinct on (dcl.passport_num) 
            dt.transaction_date AS event_dt,
            dcl.passport_num AS passport,
            concat(dcl.last_name, ' ', dcl.first_name, ' ', dcl.patronymic) AS fio,
            dcl.phone AS phone,
            'Просрочен паспорт' AS event_type
        FROM dwh_fact_transactions dt
        INNER JOIN dwh_dim_cards dc ON dt.card_num = dc.card_num
        INNER JOIN dwh_dim_accounts da ON dc.account = da.account
        INNER JOIN dwh_dim_clients dcl ON da.client = dcl.client_id
        WHERE dt.transaction_date::date = %s
        and dcl.passport_valid_to::date < dt.transaction_date::date
        and dcl.passport_valid_to is not NULL
        order by dcl.passport_num, dt.transaction_date desc;
""", (load_dt,)) 
    conn.commit()

    # Совершение операции при недействующем договоре
    cursor.execute("""
        INSERT INTO rep_fraud(
            event_dt,
            passport,
            fio,
            phone,
            event_type)
        SELECT distinct on (dcl.passport_num) 
            dt.transaction_date AS event_dt,
            dcl.passport_num AS passport,
            concat(dcl.last_name, ' ', dcl.first_name, ' ', dcl.patronymic) AS fio,
            dcl.phone AS phone,
            'Недействующий договор' AS event_type
        FROM dwh_fact_transactions dt
        INNER JOIN dwh_dim_cards dc ON dt.card_num = dc.card_num
        INNER JOIN dwh_dim_accounts da ON dc.account = da.account
        INNER JOIN dwh_dim_clients dcl ON da.client = dcl.client_id
        WHERE dt.transaction_date::date = %s
        and da.valid_to::date < dt.transaction_date::date
        and dcl.passport_valid_to is not NULL
        order by dcl.passport_num, dt.transaction_date desc;
""", (load_dt,)) 
    conn.commit()

rep_fraud(conn, '03032021')