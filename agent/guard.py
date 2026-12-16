"""Fail-closed validation for an intentionally small Spark SQL subset."""
from dataclasses import dataclass
from datetime import date
import re
import sqlglot
from sqlglot import exp
from agent.auth import Principal, TABLE_COLUMNS, visible_tables

class GuardError(ValueError):
    pass

@dataclass
class Relation:
    columns: set
    facts: set
    grain: set | None = None
    dimension: bool = False

FUNCTIONS = {'SUM','COUNT','AVG','MIN','MAX','COALESCE','NULLIF','IF','CASE','CAST','TRY_CAST','DATEDIFF','DATE_DIFF','DATE_ADD','TS_OR_DS_ADD','DATE_SUB','ABS','ROUND','LOWER','UPPER','YEAR','MONTH','DAY','DAY_OF_MONTH','EXTRACT','ROW_NUMBER'}

def _own_nodes(select, kind):
    return [n for n in select.find_all(kind) if n.find_ancestor(exp.Select) is select]

def _literal_date(node):
    if isinstance(node,exp.Cast) and node.to.sql().upper()=='DATE':
        node=node.this
    if not isinstance(node,exp.Literal) or not node.is_string or not re.fullmatch(r'\d{4}-\d{2}-\d{2}',node.this):
        raise GuardError('Partition bounds must be ISO date literals')
    try: return date.fromisoformat(node.this)
    except ValueError: raise GuardError('Invalid partition date') from None

def _conjuncts(node):
    if isinstance(node,exp.Paren): return _conjuncts(node.this)
    if isinstance(node,exp.And): return _conjuncts(node.left)+_conjuncts(node.right)
    return [node]

def _bounded(select, alias, column, sources, max_days):
    where=select.args.get('where')
    terms=_conjuncts(where.this) if where else []
    lower=[]; upper=[]
    def matches(node):
        return isinstance(node,exp.Column) and node.name.lower()==column and (node.table.lower()==alias or (not node.table and sum(column in s.columns for s in sources.values())==1))
    for term in terms:
        if isinstance(term,exp.Between) and matches(term.this):
            lower.append(_literal_date(term.args['low'])); upper.append(_literal_date(term.args['high']))
        elif isinstance(term,(exp.EQ,exp.GTE,exp.GT,exp.LTE,exp.LT)):
            if matches(term.left):
                try: value=_literal_date(term.right)
                except GuardError: continue
                if isinstance(term,(exp.EQ,exp.GTE,exp.GT)): lower.append(value)
                if isinstance(term,(exp.EQ,exp.LTE,exp.LT)): upper.append(value)
    if not lower or not upper or max(lower)>min(upper) or (min(upper)-max(lower)).days+1>max_days:
        raise GuardError('Each fact scan requires a bounded partition interval')

def validate_sql(sql: str, principal: Principal, max_days: int=93, max_rows: int=100) -> str:
    if not isinstance(sql,str) or len(sql)>100000 or not 1<=max_rows<=10000 or not 1<=max_days<=366:
        raise GuardError('Invalid query or guard limits')
    # Deliberately rejects comment markers even inside string literals.
    if any(marker in sql for marker in ('--','/*','*/')): raise GuardError('SQL comments are unsupported')
    try: statements=sqlglot.parse(sql,read='spark')
    except (sqlglot.errors.SqlglotError,RecursionError) as exc: raise GuardError('Invalid SQL') from exc
    if len(statements)!=1 or not isinstance(statements[0],exp.Select): raise GuardError('Only one SELECT is supported')
    tree=statements[0]
    # Bound AST work before recursive scope analysis or canonical serialization.
    nodes=list(tree.walk())
    if len(nodes)>2048: raise GuardError('Query expression budget exceeded')
    stack=[(tree,0)]
    while stack:
        node,depth=stack.pop()
        if depth>64: raise GuardError('Query nesting budget exceeded')
        if isinstance(node,exp.Literal) and len(node.this)>(4096 if node.is_string else 64): raise GuardError('Literal budget exceeded')
        stack.extend((child,depth+1) for child in node.iter_expressions())
    for window in tree.find_all(exp.Window):
        partitions=window.args.get('partition_by') or []
        order=window.args.get('order')
        if not isinstance(window.this,exp.RowNumber) or not partitions or not all(isinstance(c,exp.Column) for c in partitions) or not order or not all(isinstance(c.this,exp.Column) for c in order.expressions) or window.args.get('spec') or window.args.get('alias'):
            raise GuardError('Only simple partitioned ROW_NUMBER windows supported')
    denied=(exp.Union,exp.Intersect,exp.Except,exp.Lateral,exp.Unnest,exp.Pivot)
    if any(isinstance(n,denied) for n in tree.walk()): raise GuardError('Unsupported query construct')
    for func in tree.find_all(exp.Func):
        name=func.name.upper() if isinstance(func,exp.Anonymous) else func.sql_name().upper()
        if name not in FUNCTIONS and not isinstance(func,(exp.And,exp.Or)):
            raise GuardError('Function is not allowed')
    permissions=visible_tables(principal)
    if not permissions: raise GuardError('Unauthorized')

    visited=set()
    def analyze(select, inherited):
        visited.add(id(select))
        if not isinstance(select,exp.Select): raise GuardError('Only SELECT relations are supported')
        for key,value in select.args.items():
            if value and key not in {'expressions','from_','joins','where','group','having','order','limit','with_','distinct'}:
                raise GuardError('Unsupported SELECT clause')
        ctes=dict(inherited)
        with_clause=select.args.get('with_')
        if with_clause:
            if with_clause.args.get('recursive'): raise GuardError('Recursive CTE unsupported')
            for cte in with_clause.expressions:
                name=cte.alias.lower()
                if not name or cte.args['alias'].args.get('columns') or name in ctes: raise GuardError('Invalid CTE alias')
                ctes[name]=analyze(cte.this,ctes)
        sources={}; bases=[]
        def source(node):
            table_alias=node.args.get('alias')
            if table_alias and table_alias.args.get('columns'): raise GuardError('Relation column renaming unsupported')
            if isinstance(node,exp.Table):
                if any(v for k,v in node.args.items() if k not in {'this','alias','db','catalog'}) or node.db or node.catalog or not isinstance(node.this,exp.Identifier): raise GuardError('Only published catalog tables allowed')
                name=node.name.lower()
                if name in ctes: relation=ctes[name]
                else:
                    if name not in permissions: raise GuardError('Unauthorized relation')
                    relation=Relation(set(permissions[name]),set() if name=='dwd_users' else {name},dimension=name=='dwd_users')
                    bases.append((node.alias_or_name.lower(),name))
            elif isinstance(node,exp.Subquery): relation=analyze(node.this,ctes)
            else: raise GuardError('Unsupported relation')
            alias=node.alias_or_name.lower()
            if not alias or alias in sources: raise GuardError('Ambiguous relation alias')
            sources[alias]=relation
            return alias,relation
        from_clause=select.args.get('from_')
        if from_clause:
            source(from_clause.this)
        joins=select.args.get('joins') or []
        equalities=[]
        def equivalent(a,b):
            reached={a}
            while True:
                expanded=reached | {y for x,y in equalities if x in reached} | {x for x,y in equalities if y in reached}
                if expanded==reached: return b in reached
                reached=expanded
        for join in joins:
            left=dict(sources); alias,relation=source(join.this)
            if any(not r.facts and not r.dimension and r.grain!=set() for r in sources.values()): raise GuardError('Unproven dimension cardinality')
            on=join.args.get('on')
            if not on or join.args.get('using') or join.args.get('method') or join.args.get('kind')=='CROSS': raise GuardError('Explicit safe JOIN condition required')
            terms=_conjuncts(on)
            pairs=[]
            for term in terms:
                if isinstance(term,exp.EQ) and isinstance(term.left,exp.Column) and isinstance(term.right,exp.Column): pairs.append((term.left,term.right))
            equalities.extend(((a.table.lower(),a.name.lower()),(b.table.lower(),b.name.lower())) for a,b in pairs)
            for old_alias,old in left.items():
                if not (old.facts and relation.facts): continue
                if old.grain is None or relation.grain is None: raise GuardError('Facts must be separately aggregated before joining')
                if not old.grain and not relation.grain:
                    if not isinstance(on,exp.EQ) or not all(isinstance(n,exp.Literal) for n in (on.left,on.right)) or on.left.this!=on.right.this: raise GuardError('Scalar aggregate JOIN requires equality')
                    continue
                matched_old=set(); matched_new=set()
                for a,b in pairs:
                    if a.table.lower()==alias and b.table.lower()==old_alias: a,b=b,a
                    if a.table.lower()==old_alias and b.table.lower()==alias: matched_old.add(a.name.lower()); matched_new.add(b.name.lower())
                if not all(any(equivalent((old_alias,k),(alias,n)) for n in relation.grain) for k in old.grain) or not all(any(equivalent((old_alias,k),(alias,n)) for k in old.grain) for n in relation.grain): raise GuardError('JOIN must cover complete aggregate grain')
            # Dimension joins must use its unique key; no tautological fact/dimension joins.
            if relation.dimension or any(r.dimension for r in left.values()):
                dimension_aliases={a for a,r in sources.items() if r.dimension}
                if not any(a.name.lower()==b.name.lower()=='user_id' and ((a.table.lower()==alias and b.table.lower() in left and (alias in dimension_aliases or b.table.lower() in dimension_aliases)) or (b.table.lower()==alias and a.table.lower() in left and (alias in dimension_aliases or a.table.lower() in dimension_aliases))) for a,b in pairs):
                    raise GuardError('Dimension JOIN must use user_id')
        group_clause=select.args.get('group')
        if group_clause and (any(v for k,v in group_clause.args.items() if k!='expressions') or any(type(n).__name__ in {'Rollup','Cube','GroupingSets'} for n in group_clause.walk())):
            raise GuardError('Unsupported grouping form')
        physical_columns=set().union(*TABLE_COLUMNS.values())
        for projection in select.expressions:
            if projection.alias and projection.alias.lower() in physical_columns:
                base=projection.this
                if not isinstance(base,exp.Column) or base.name.lower()!=projection.alias.lower():
                    raise GuardError('Output alias shadows physical column')
        output_aliases={e.alias.lower() for e in select.expressions if e.alias}
        for column in _own_nodes(select,exp.Column):
            name=column.name.lower(); table=column.table.lower()
            if column.db or column.catalog: raise GuardError('Qualified column catalogs unsupported')
            if column.is_star: raise GuardError('Wildcard projection unsupported')
            if table:
                if table not in sources or name not in sources[table].columns: raise GuardError('Unauthorized or unknown column')
            else:
                matches=sum(name in relation.columns for relation in sources.values())
                if matches!=1:
                    clause=column.find_ancestor(exp.Order,exp.Group,exp.Having)
                    if not (matches==0 and name in output_aliases and clause and not column.find_ancestor(exp.Func,exp.Window)): raise GuardError('Unknown or ambiguous column')
        for star in _own_nodes(select,exp.Star):
            if not isinstance(star.parent,exp.Count): raise GuardError('Wildcard projection unsupported')
        # Nested expressions/correlations are not part of this safe subset. FROM subqueries were recursively checked.
        for sub in _own_nodes(select,exp.Subquery):
            if not isinstance(sub.parent,(exp.From,exp.Join)): raise GuardError('Correlated/scalar subqueries unsupported')
        for alias,name in bases:
            if name!='dwd_users': _bounded(select,alias,'dt',sources,max_days)
        outputs=set(); group=select.args.get('group'); grain=set() if group else None
        expressions=select.expressions
        aggregate=any(_own_nodes(select,exp.AggFunc))
        if aggregate and not group: grain=set()
        group_sql={e.sql(dialect='spark').lower() for e in group.expressions} if group else set()
        covered=set()
        for expression in expressions:
            name=expression.alias_or_name.lower()
            if not name or name in outputs: raise GuardError('Projections require distinct names')
            outputs.add(name)
            base=expression.this if isinstance(expression,exp.Alias) else expression
            if base.sql(dialect='spark').lower() in group_sql: grain.add(name); covered.add(base.sql(dialect='spark').lower())
        if group_sql-covered: raise GuardError('All aggregate grouping keys must be projected')
        facts=set().union(*(r.facts for r in sources.values())) if sources else set()
        if grain is None and len(sources)==1:
            # Preserve grain only for direct projections, never guessed expression aliases.
            rel=next(iter(sources.values()))
            if rel.grain is not None:
                mapping={(e.this if isinstance(e,exp.Alias) else e).name.lower():e.alias_or_name.lower() for e in expressions if isinstance(e.this if isinstance(e,exp.Alias) else e,exp.Column)}
                if rel.grain.issubset(mapping): grain={mapping[k] for k in rel.grain}
        dimension=False
        if len(sources)==1 and not joins and not group and not aggregate:
            original=next(iter(sources.values()))
            dimension=original.dimension and any(isinstance(e,exp.Column) and e.name.lower()=='user_id' and e.alias_or_name.lower()=='user_id' for e in expressions)
        if not sources: grain=set()
        return Relation(outputs,facts,grain,dimension)

    analyze(tree,{})
    if any(id(s) not in visited for s in tree.find_all(exp.Select)): raise GuardError('Unvalidated nested query unsupported')
    for limit in tree.find_all(exp.Limit):
        value=limit.expression
        if not isinstance(value,exp.Literal) or value.is_string or not value.this.isdigit(): raise GuardError('LIMIT requires a positive integer')
        if int(value.this)<1: raise GuardError('LIMIT requires a positive integer')
        limit.set('expression',exp.Literal.number(min(int(value.this),max_rows)))
    if not tree.args.get('limit'): tree.limit(max_rows,copy=False)
    return tree.sql(dialect='spark')
