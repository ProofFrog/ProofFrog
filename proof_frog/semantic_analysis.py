import os
import sys
import copy
from collections.abc import Callable
from typing import Optional, TypeVar, Union, TypeAlias
from sympy import Integer, Rational, Symbol
from . import advantage
from . import frog_ast
from . import frog_parser
from . import proof_engine
from . import structural_rules
from . import suggestions as _suggestions
from . import upto
from . import visitors
from .transforms.symbolic import sympy_to_expression


class FailedTypeCheck(Exception):
    pass


def _collect_advantage_references(
    node: frog_ast.ASTNode,
) -> list[frog_ast.AdvantageReference]:
    """All ``advantage(...)`` references in a claimed-bound expression.

    Does not descend into a reference's notion/reduction (their names are
    validated as games/reductions, not as claim free variables).
    """
    found: list[frog_ast.AdvantageReference] = []

    def walk(current: frog_ast.ASTNode) -> None:
        if isinstance(current, frog_ast.AdvantageReference):
            found.append(current)
            return
        for attr in vars(current):
            value = getattr(current, attr)
            children = value if isinstance(value, (list, tuple)) else [value]
            for child in children:
                if isinstance(child, frog_ast.ASTNode):
                    walk(child)

    walk(node)
    return found


def _collect_claim_variables(node: frog_ast.ASTNode) -> list[frog_ast.Variable]:
    """Bare variables in a claimed-bound expression, outside ``advantage(...)``.

    Reduction/notion arguments inside an ``advantage(...)`` reference are game
    arguments, not claim free variables, so its subtree is skipped.
    """
    found: list[frog_ast.Variable] = []

    def walk(current: frog_ast.ASTNode) -> None:
        if isinstance(current, frog_ast.AdvantageReference):
            return
        if isinstance(current, frog_ast.Variable):
            found.append(current)
            return
        for attr in vars(current):
            value = getattr(current, attr)
            children = value if isinstance(value, (list, tuple)) else [value]
            for child in children:
                if isinstance(child, frog_ast.ASTNode):
                    walk(child)

    walk(node)
    return found


def check_well_formed(
    root: frog_ast.Root,
    file_name: str,
    allowed_root: Optional[str] = None,
) -> None:
    try:
        _check_well_formed(root, file_name, allowed_root)
    except visitors.InstantiationError as e:
        # A scheme/primitive field would capture a name in its instantiation
        # arguments (F-341), or a scheme field's initializer (F-356) or a
        # scheme or primitive parameter (F-374) converts the value it
        # stores: report it as an ordinary type error.
        print_error(root, str(e), file_name)


def _check_well_formed(
    root: frog_ast.Root,
    file_name: str,
    allowed_root: Optional[str] = None,
) -> None:
    parse_cache = name_resolution(root, file_name, allowed_root=allowed_root)

    import_namespace: dict[str, frog_ast.Root | frog_ast.Game] = {}
    file_name_mapping: dict[str, str] = {}
    if isinstance(root, (frog_ast.GameFile, frog_ast.Scheme, frog_ast.ProofFile)):
        for imp in root.imports:
            resolved = frog_parser.resolve_import_path(
                imp.filename, file_name, allowed_root=allowed_root
            )
            parsed_file = parse_cache.get(resolved)
            if parsed_file is None:
                path_hint = ""
                path_suggestion = _suggestions.suggest_path(resolved)
                if path_suggestion:
                    suggested_name = os.path.basename(path_suggestion)
                    path_hint = f" (did you mean '{suggested_name}'?)"
                raise FileNotFoundError(
                    f"{file_name}:{imp.line_num}: imported file not found: "
                    f"'{imp.filename}'{path_hint}"
                )
            name = imp.rename if imp.rename else parsed_file.get_export_name()
            import_namespace[name] = parsed_file
            file_name_mapping[name] = resolved
    if isinstance(root, frog_ast.ProofFile):
        check_proof_well_formed(root, file_name, import_namespace, file_name_mapping)
    else:
        CheckTypeVisitor(import_namespace, file_name, file_name_mapping).visit(root)


def name_resolution(
    initial_root: frog_ast.Root,
    initial_file_name: str,
    allowed_root: Optional[str] = None,
) -> dict[str, frog_ast.Root]:
    all_imports: dict[str, frog_ast.Root] = {}

    def do_name_resolution(root: frog_ast.Root, file_name: str) -> None:
        import_namespace: dict[str, frog_ast.Game | frog_ast.Root] = {}
        if isinstance(root, (frog_ast.GameFile, frog_ast.Scheme, frog_ast.ProofFile)):
            for imp in root.imports:
                resolved = frog_parser.resolve_import_path(
                    imp.filename, file_name, allowed_root=allowed_root
                )
                if resolved in all_imports:
                    definition = all_imports[resolved]
                    import_namespace[
                        imp.rename if imp.rename else definition.get_export_name()
                    ] = definition
                    continue

                try:
                    parsed_file = frog_parser.parse_file(resolved)
                except FileNotFoundError:
                    path_hint = ""
                    path_suggestion = _suggestions.suggest_path(resolved)
                    if path_suggestion:
                        suggested_name = os.path.basename(path_suggestion)
                        path_hint = f" (did you mean '{suggested_name}'?)"
                    raise FileNotFoundError(
                        f"{file_name}:{imp.line_num}: imported file not found: "
                        f"'{imp.filename}'{path_hint}"
                    ) from None
                do_name_resolution(parsed_file, resolved)
                name = imp.rename if imp.rename else parsed_file.get_export_name()
                import_namespace[name] = parsed_file
                all_imports[resolved] = parsed_file
        violations = structural_rules.check_structural_rules(root)
        if violations:
            print_error(violations[0].node, violations[0].message, file_name)
        NameResolutionVisitor(import_namespace, file_name).visit(root)

    do_name_resolution(initial_root, initial_file_name)
    return all_imports


T = TypeVar("T", bound=Union[frog_ast.Primitive, frog_ast.Scheme, frog_ast.Game])
PossibleType: TypeAlias = (
    None | frog_ast.Type | visitors.InstantiableType | list[visitors.InstantiableType]
)

VariableTypeMapStackType: TypeAlias = Optional[
    list[
        dict[
            str,
            PossibleType,
        ]
    ]
]


class VariableTypeVisitor(visitors.Visitor[None]):
    def should_descend(self, node: frog_ast.ASTNode) -> bool:
        # An advantage clause (helper game) and a claimed ``bound:`` (proof) are
        # self-contained declared bounds over their own symbol vocabulary
        # (query counts, adversary references), checked separately by
        # ``_check_advantage_clause`` / ``_check_claimed_bound``; the generic
        # name-resolution / type-checking walk must not descend into them, since
        # their free variables are not ordinary in-scope symbols.
        return not isinstance(node, (frog_ast.AdvantageClause, frog_ast.ClaimedBound))

    def __init__(
        self,
        import_namespace: dict[str, frog_ast.Root | frog_ast.Game],
        variable_type_map_stack: VariableTypeMapStackType = None,
        instantiation_namespace: Optional[frog_ast.Namespace] = None,
    ) -> None:
        self.import_namespace = import_namespace
        self.variable_type_map_stack = (
            variable_type_map_stack if variable_type_map_stack is not None else [{}]
        )
        self.instantiation_namespace: frog_ast.Namespace = (
            instantiation_namespace if instantiation_namespace is not None else {}
        )
        # F-423: the names declared as types (the bare kind `Set`: a `Set K`
        # parameter, a `Set K = ...;` alias, a `let:` `Set K;`), each set with
        # the scope frame that declares them. Every other declaration declares
        # a value, and the name map alone cannot tell the two apart: a value
        # `K d;` and an alias `Set D = K;` are both recorded as `K`.
        self.type_name_frames: list[tuple[dict[str, PossibleType], set[str]]] = []

    def _declare_type_name(self, name: str) -> None:
        frame = self.variable_type_map_stack[-1]
        for declared_in, names in self.type_name_frames:
            if declared_in is frame:
                names.add(name)
                return
        self.type_name_frames.append((frame, {name}))

    def type_names_declared_in(self, frame: dict[str, PossibleType]) -> set[str]:
        """The names *frame* declares as types (F-423)."""
        for declared_in, names in self.type_name_frames:
            if declared_in is frame:
                return names
        return set()

    def names_a_value(self, name: str) -> bool:
        """True if the innermost declaration of *name* in scope declares a
        value: anything but a bare `Set` parameter, a `Set` alias or a `let:`
        `Set` entry (F-423). An imported primitive, scheme or game and an
        unknown name are not values here."""
        for frame in reversed(self.variable_type_map_stack):
            if name in frame:
                return name not in self.type_names_declared_in(frame)
        return False

    def instantiate_and_get_type(
        self,
        root: T,
        args: list[frog_ast.Expression],
        name: str,
        just_methods: bool = False,
    ) -> visitors.InstantiableType:
        return get_type_from_instantiable(
            name,
            proof_engine.instantiate(
                root,
                args,
                self.instantiation_namespace,
                arg_types=self._argument_types(args),
            ),
            just_methods,
        )

    def visit_scheme(self, scheme: frog_ast.Scheme) -> None:
        # Make 'this' available in scheme method bodies so that
        # this.Method() calls resolve correctly.
        self_type = get_type_from_instantiable(scheme.name, scheme)
        self.variable_type_map_stack[-1]["this"] = self_type

    def visit_game(self, game: frog_ast.Game) -> None:
        game_type = get_type_from_instantiable(game.name, game)
        self.variable_type_map_stack[-1][game.name] = game_type
        self.variable_type_map_stack.append({})

    def leave_game(self, _: frog_ast.Game) -> None:
        self.variable_type_map_stack.pop()

    def visit_parameter(self, param: frog_ast.Parameter) -> None:
        resolved_type: PossibleType = param.type
        if isinstance(param.type, frog_ast.Variable):
            resolved_type = self.get_type(param.type.name)
        elif isinstance(param.type, frog_ast.FieldAccess) and isinstance(
            param.type.the_object, frog_ast.Variable
        ):
            obj_type = self.get_type(param.type.the_object.name)
            if isinstance(obj_type, visitors.InstantiableType):
                member = obj_type.members.get(param.type.name)
                if member is not None:
                    resolved_type = member  # type: ignore[assignment]
        self.variable_type_map_stack[-1][param.name] = resolved_type
        if param.type == frog_ast.SetType():
            self._declare_type_name(param.name)

    def leave_field(self, field: frog_ast.Field) -> None:
        was_scheme = False
        if isinstance(field.type, frog_ast.SetType) and not field.type.parameterization:
            self._declare_type_name(field.name)
            the_type = (
                field.value
                if isinstance(field.value, frog_ast.Variable)
                else frog_ast.Variable(field.name)
            )
            self.variable_type_map_stack[-1][field.name] = the_type
        else:
            if isinstance(field.type, frog_ast.Variable):
                if (
                    isinstance(field.value, frog_ast.FuncCall)
                    and isinstance(field.value.func, frog_ast.Variable)
                    and field.value.func.name in self.import_namespace
                ):
                    root = self.import_namespace[field.value.func.name]
                    if not isinstance(
                        root, (frog_ast.Primitive, frog_ast.Scheme, frog_ast.Game)
                    ):
                        print_error(
                            field,
                            f"{field} should be a primitive, scheme, or game to be instantiated",
                        )
                        return
                    instantiated_scheme = proof_engine.instantiate(
                        root,
                        field.value.args,
                        self.instantiation_namespace,
                        arg_types=self._argument_types(field.value.args),
                    )
                    instantiated_type = get_type_from_instantiable(
                        field.value.func.name, instantiated_scheme
                    )
                    self.variable_type_map_stack[-1][field.name] = instantiated_type
                    self.instantiation_namespace[field.name] = instantiated_scheme
                    was_scheme = True
                else:
                    self.variable_type_map_stack[-1][field.name] = self.get_type(
                        field.type.name
                    )
            else:
                self.variable_type_map_stack[-1][field.name] = field.type
        if not was_scheme:
            # Set field aliases: Set Key = [A, B] stores a ProductType so that
            # when Key appears in a type position, it resolves to [A, B] (a Type).
            if isinstance(field.value, frog_ast.Tuple) and all(
                isinstance(v, frog_ast.Type) for v in field.value.values
            ):
                product = frog_ast.ProductType(
                    [v for v in field.value.values if isinstance(v, frog_ast.Type)]
                )
                product.line_num = field.value.line_num
                product.column_num = field.value.column_num
                self.instantiation_namespace[field.name] = product
            else:
                self.instantiation_namespace[field.name] = field.value

    def visit_reduction(self, reduction: frog_ast.Reduction) -> None:
        reduction_type = get_type_from_instantiable(reduction.name, reduction)
        self.variable_type_map_stack[-1][reduction.name] = reduction_type
        self.variable_type_map_stack.append({})

        if reduction.to_use.name not in self.import_namespace:
            print_error(reduction, f"{reduction.to_use.name} not found in imports")
        if reduction.play_against.name not in self.import_namespace:
            print_error(
                reduction, f"{reduction.play_against.name} not found in imports"
            )
        challenger_definition = self.import_namespace[reduction.to_use.name]
        if not isinstance(challenger_definition, frog_ast.GameFile):
            print_error(reduction, "Challenger should be a game file")
            return

        if len(challenger_definition.games[0].parameters) != len(reduction.to_use.args):
            print_error(
                reduction, "Challenger is being supplied incorrect number of arguments"
            )

        # We've checked earlier that the two games must have the same method signatures,
        # so we can choose an arbitrary one
        self.variable_type_map_stack[-1]["challenger"] = self.instantiate_and_get_type(
            challenger_definition.games[0],
            reduction.to_use.args,
            reduction.to_use.name,
            True,
        )

    def leave_reduction(self, _: frog_ast.Reduction) -> None:
        self.variable_type_map_stack.pop()

    def visit_method(self, method: frog_ast.Method) -> None:
        self.variable_type_map_stack.append(
            dict(
                zip(
                    (param.name for param in method.signature.parameters),
                    (param.type for param in method.signature.parameters),
                )
            )
        )

    def leave_method(self, _: frog_ast.Method) -> None:
        self.variable_type_map_stack.pop()

    def leave_assignment(self, assignment: frog_ast.Assignment) -> None:
        if assignment.the_type is not None:
            assert isinstance(assignment.var, frog_ast.Variable)
            self.variable_type_map_stack[-1][assignment.var.name] = assignment.the_type

    def leave_sample(self, sample: frog_ast.Sample) -> None:
        if sample.the_type is not None:
            assert isinstance(sample.var, frog_ast.Variable)
            self.variable_type_map_stack[-1][sample.var.name] = sample.the_type

    def leave_unique_sample(self, unique_sample: frog_ast.UniqueSample) -> None:
        if unique_sample.the_type is not None:
            assert isinstance(unique_sample.var, frog_ast.Variable)
            self.variable_type_map_stack[-1][
                unique_sample.var.name
            ] = unique_sample.the_type

    def visit_variable_declaration(
        self, declaration: frog_ast.VariableDeclaration
    ) -> None:
        self.variable_type_map_stack[-1][declaration.name] = declaration.type

    def visit_block(self, _: frog_ast.Block) -> None:
        self.variable_type_map_stack.append({})

    def leave_block(self, _: frog_ast.Block) -> None:
        self.variable_type_map_stack.pop()

    def visit_numeric_for(self, numeric_for: frog_ast.NumericFor) -> None:
        self.variable_type_map_stack.append({numeric_for.name: frog_ast.IntType()})

    def leave_numeric_for(self, _: frog_ast.NumericFor) -> None:
        self.variable_type_map_stack.pop()

    def visit_generic_for(self, generic_for: frog_ast.GenericFor) -> None:
        self.variable_type_map_stack.append(
            {generic_for.var_name: generic_for.var_type}
        )

    def leave_generic_for(self, _: frog_ast.GenericFor) -> None:
        self.variable_type_map_stack.pop()

    def _argument_types(
        self, args: list[frog_ast.Expression]
    ) -> list[Optional[frog_ast.Type]]:
        """The type of each argument that is a name or an integer literal
        (None for any other argument, or a name whose type is not a type):
        instantiation needs them to tell an argument its parameter would
        convert (an Int into a ModInt, F-374)."""
        types: list[Optional[frog_ast.Type]] = []
        for arg in args:
            found: PossibleType = None
            if isinstance(arg, frog_ast.Variable):
                found = self.get_type(arg.name)
            elif isinstance(arg, frog_ast.Integer):
                found = frog_ast.IntType()
            types.append(found if isinstance(found, frog_ast.Type) else None)
        return types

    def get_type(self, name: str) -> PossibleType:
        for the_map in reversed(self.variable_type_map_stack):
            if name in the_map:
                return the_map[name]
        if name in self.import_namespace:
            instantiable = self.import_namespace[name]
            if isinstance(instantiable, frog_ast.GameFile):
                game_array = [
                    get_type_from_instantiable(game.name, game)
                    for game in instantiable.games
                ]
                return game_array
            if not isinstance(
                instantiable, (frog_ast.Primitive, frog_ast.Scheme, frog_ast.Game)
            ):
                return None
            return get_type_from_instantiable(name, instantiable)

        return None

    def visit_induction(self, induction: frog_ast.Induction) -> None:
        self.variable_type_map_stack.append({})
        self.variable_type_map_stack[-1][induction.name] = frog_ast.IntType()

    def result(self) -> None:
        return None


class NameResolutionVisitor(VariableTypeVisitor):
    def __init__(
        self, import_namespace: dict[str, frog_ast.Root | frog_ast.Game], file_name: str
    ) -> None:
        super().__init__(import_namespace)
        self.file_name = file_name
        self.in_field_access = False
        self.in_parameter_type = False
        self.defining_variable: Optional[frog_ast.Expression] = None
        # The game or reduction whose body is being walked, and the type this
        # walk registered for each game and reduction name it has entered, with
        # its node. A call on a name bound to one of these types reaches a
        # game's methods rather than a primitive's or scheme's.
        self.enclosing_game: Optional[frog_ast.Game] = None
        self.game_types: list[tuple[PossibleType, frog_ast.Game]] = []

    def _check_duplicate_names(
        self, node: frog_ast.Primitive | frog_ast.Scheme | frog_ast.Game
    ) -> None:
        """Check for duplicated field, method, and parameter names."""
        field_names = [field.name for field in node.fields]
        if len(field_names) != len(set(field_names)):
            print_error(node.fields[0], "Duplicated field name", self.file_name)

        method_signatures = (
            node.methods
            if isinstance(node, frog_ast.Primitive)
            else [method.signature for method in node.methods]
        )
        method_names = [method.name for method in method_signatures]
        if len(method_names) != len(set(method_names)):
            print_error(node.methods[0], "Duplicated method name", self.file_name)

        param_names = [param.name for param in node.parameters]
        if len(param_names) != len(set(param_names)):
            print_error(node, "Duplicated parameter name", self.file_name)

    def visit_primitive(self, primitive: frog_ast.Primitive) -> None:
        self._check_duplicate_names(primitive)

    def visit_method_signature(
        self, method_signature: frog_ast.MethodSignature
    ) -> None:
        parameter_names = [param.name for param in method_signature.parameters]
        if len(parameter_names) != len(set(parameter_names)):
            print_error(method_signature, "Duplicated parameter name", self.file_name)
        # F-340: a signature's types may not name one of the method's own
        # parameters (`O(Int n, BitString<n> m)`). The typechecker would bind
        # that `n` to the parameter (a type depending on the call's argument),
        # while the engine binds it to the outer name when it instantiates the
        # game, so the two layers would disagree about the method's type.
        signature_type_names: set[str] = set()
        for param in method_signature.parameters:
            signature_type_names |= visitors.referenced_variable_names(param.type)
        signature_type_names |= visitors.referenced_variable_names(
            method_signature.return_type
        )
        for name in parameter_names:
            if name in signature_type_names:
                print_error(
                    method_signature,
                    f"Parameter '{name}' of method '{method_signature.name}' is "
                    "used in the method signature's types",
                    self.file_name,
                    hint=(
                        "A method's parameter and return types may not depend "
                        "on its own parameters; rename the parameter"
                    ),
                )

    def visit_game_file(self, game_file: frog_ast.GameFile) -> None:
        for index, game in enumerate(game_file.games):
            other_game = game_file.games[1 - index]
            other_method_names = [m.signature.name for m in other_game.methods]
            for method_signature in [method.signature for method in game.methods]:
                if not [
                    other
                    for other in other_game.methods
                    if other.signature == method_signature
                ]:
                    # Same name but different signature?
                    if method_signature.name in other_method_names:
                        other_sig = next(
                            m.signature
                            for m in other_game.methods
                            if m.signature.name == method_signature.name
                        )
                        print_error(
                            method_signature,
                            f"Method '{method_signature.name}' has different"
                            f" signatures in {game.name} and"
                            f" {other_game.name}:"
                            f" {method_signature} vs {other_sig}",
                            self.file_name,
                        )
                    else:
                        suggestion = _suggestions.suggest_identifier(
                            method_signature.name, other_method_names
                        )
                        hint = f"did you mean '{suggestion}'?" if suggestion else ""
                        print_error(
                            method_signature,
                            f"{method_signature} does not exist in"
                            f" paired game {other_game.name}",
                            self.file_name,
                            hint=hint,
                        )
            if len(game.parameters) != len(other_game.parameters):
                print_error(
                    game,
                    f"Games must have matching parameters:"
                    f" {game.name} has {len(game.parameters)}"
                    f" but {other_game.name} has"
                    f" {len(other_game.parameters)}",
                    self.file_name,
                )
            for param_index, param in enumerate(game.parameters):
                if param.type != other_game.parameters[param_index].type:
                    print_error(
                        game,
                        f"Parameter {param_index + 1} type mismatch:"
                        f" {game.name} has {param.type}"
                        f" but {other_game.name} has"
                        f" {other_game.parameters[param_index].type}",
                        self.file_name,
                    )

        for param in game_file.games[0].parameters:
            if isinstance(param.type, frog_ast.Variable):
                imported = self.import_namespace.get(param.type.name)
                if isinstance(imported, frog_ast.Scheme):
                    print_error(
                        param,
                        f"Game parameter '{param.name}' has type"
                        f" '{param.type.name}' which is a scheme;"
                        f" game parameters must be primitives",
                        self.file_name,
                    )

        if game_file.games[0].name == game_file.games[1].name:
            print_error(
                game_file, "Cannot have two games with the same name", self.file_name
            )

        if game_file.advantage is not None:
            self._check_advantage_clause(game_file)

    def _check_advantage_clause(self, game_file: frog_ast.GameFile) -> None:
        """Check an ``advantage <= ...`` clause is well-formed.

        The bound's free variables must each be either a game parameter or a
        per-oracle query count ``count_<OracleName>`` naming a (non-Initialize)
        oracle of the games, and the bound must be numeric arithmetic (``+``,
        ``-``, ``*``, ``/``, ``^``, ``|.|``, literals) -- no set/boolean
        operators.
        """
        clause = game_file.advantage
        assert clause is not None
        params = {p.name for p in game_file.games[0].parameters}
        oracle_counts = {
            f"count_{m.signature.name}"
            for game in game_file.games
            for m in game.methods
            if m.signature.name != "Initialize"
        }
        for var in visitors.VariableCollectionVisitor().visit(clause.bound):
            if var.name in params or var.name in oracle_counts:
                continue
            if var.name.startswith("count_"):
                oracle = var.name[len("count_") :]
                print_error(
                    clause,
                    f"advantage bound references count of unknown oracle"
                    f" '{oracle}'; no such method in the games",
                    self.file_name,
                )
            else:
                print_error(
                    clause,
                    f"advantage bound references unknown variable '{var.name}';"
                    f" only game parameters and per-oracle counts"
                    f" (count_<Oracle>) may appear",
                    self.file_name,
                )
        numeric_operators = {
            frog_ast.BinaryOperators.ADD,
            frog_ast.BinaryOperators.SUBTRACT,
            frog_ast.BinaryOperators.MULTIPLY,
            frog_ast.BinaryOperators.DIVIDE,
            frog_ast.BinaryOperators.EXPONENTIATE,
        }

        def check_numeric(expr: frog_ast.ASTNode) -> None:
            if isinstance(expr, frog_ast.BinaryOperation):
                if expr.operator not in numeric_operators:
                    print_error(
                        clause,
                        f"advantage bound must be numeric arithmetic; operator"
                        f" '{expr.operator.value}' is not allowed",
                        self.file_name,
                    )
                check_numeric(expr.left_expression)
                check_numeric(expr.right_expression)
            elif isinstance(expr, frog_ast.UnaryOperation):
                if expr.operator not in (
                    frog_ast.UnaryOperators.SIZE,
                    frog_ast.UnaryOperators.MINUS,
                ):
                    print_error(
                        clause,
                        f"advantage bound must be numeric arithmetic; operator"
                        f" '{expr.operator.value}' is not allowed",
                        self.file_name,
                    )
                check_numeric(expr.expression)

        check_numeric(clause.bound)

        # Soundness guardrail: a bound that *decreases* as an oracle count grows
        # would make the advantage synthesizer's count over-approximation and
        # integer `calls` pin unsound (they substitute an upper bound for the
        # count). Reject a provably-decreasing bound; a merely undecidable one is
        # left to the synthesizer, which keeps such a term opaque.
        issue = advantage.count_monotonicity_issue(clause.bound)
        if issue is not None and issue[1]:
            print_error(
                clause,
                f"advantage bound must be nondecreasing in each query count, but"
                f" it decreases as '{issue[0]}' grows; more queries cannot lower"
                f" the distinguishing advantage",
                self.file_name,
            )

    def visit_proof_file(self, proof_file: frog_ast.ProofFile) -> None:
        if proof_file.claimed_bound is not None:
            self._check_claimed_bound(proof_file)

    def _check_claimed_bound(self, proof_file: frog_ast.ProofFile) -> None:
        """Check a proof's ``bound:`` clause is well-formed.

        Each ``advantage(notion compose reduction)`` must name an assumed/lemma
        notion and a reduction declared in the proof file whose composed game is
        that notion (``advantage(notion)`` for a directly-played hop needs only
        the notion). Each bare variable must be a per-oracle count
        ``count_<Oracle>`` naming a (non-Initialize) oracle of the theorem game,
        or a ``let:`` parameter. The grammar already restricts the clause to
        numeric arithmetic, so no operator check is needed here.
        """
        claim = proof_file.claimed_bound
        assert claim is not None
        bound = claim.bound

        assumption_names = {frog_ast.notion_key(a).name for a in proof_file.assumptions}
        assumption_names |= {
            frog_ast.notion_key(lemma.game).name for lemma in proof_file.lemmas
        }
        reductions = {
            helper.name: helper
            for helper in proof_file.helpers
            if isinstance(helper, frog_ast.Reduction)
        }
        let_names = {field.name for field in proof_file.lets}
        theorem_oracles: set[str] = set()
        theorem_game = frog_ast.notion_game(proof_file.theorem)
        theorem_def = self.import_namespace.get(theorem_game.name)
        if isinstance(theorem_def, frog_ast.GameFile):
            theorem_oracles = {
                method.signature.name
                for game in theorem_def.games
                for method in game.methods
                if method.signature.name != "Initialize"
            }

        for ref in _collect_advantage_references(bound):
            # An event reference `advantage(event f of P(a) compose R)` is keyed
            # on the event's synthetic notion; its reduction composes `P`.
            notion = frog_ast.notion_key(ref.notion)
            composed = frog_ast.notion_game(ref.notion)
            if ref.reduction is not None:
                reduction = reductions.get(ref.reduction.name)
                if reduction is None:
                    print_error(
                        claim,
                        f"claimed bound references undeclared reduction"
                        f" '{ref.reduction.name}'; declare it in the proof file",
                        self.file_name,
                    )
                    continue
                if reduction.to_use.name != composed.name:
                    print_error(
                        claim,
                        f"reduction '{ref.reduction.name}' composes"
                        f" '{reduction.to_use.name}', not the referenced notion"
                        f" '{composed.name}'",
                        self.file_name,
                    )
            if notion.name not in assumption_names:
                hint = (
                    " (for a reduction hop write" " 'advantage(notion compose R)')"
                    if ref.reduction is None
                    else ""
                )
                print_error(
                    claim,
                    f"claimed bound references '{ref.notion}', which is not an"
                    f" assumed or lemma security notion{hint}",
                    self.file_name,
                )

        for var in _collect_claim_variables(bound):
            if var.name in let_names:
                continue
            if var.name.startswith("count_"):
                oracle = var.name[len("count_") :]
                if oracle not in theorem_oracles:
                    print_error(
                        claim,
                        f"claimed bound references count of unknown oracle"
                        f" '{oracle}'; no such oracle in the theorem game"
                        f" {theorem_game.name}",
                        self.file_name,
                    )
                continue
            print_error(
                claim,
                f"claimed bound references unknown variable '{var.name}'; only"
                f" per-oracle counts (count_<Oracle>), let parameters, and"
                f" advantage(...) references may appear",
                self.file_name,
            )

    def visit_scheme(self, scheme: frog_ast.Scheme) -> None:
        super().visit_scheme(scheme)
        self._check_duplicate_names(scheme)
        for sample_node, method_name in _deterministic_methods_with_sampling(scheme):
            print_error(
                sample_node,
                f"method '{method_name}' is declared 'deterministic' but its "
                f"body samples randomness; a deterministic method must be "
                f"sampling-free (same inputs must always yield the same output)",
                self.file_name,
            )
        if scheme.primitive_name not in self.import_namespace:
            suggestion = _suggestions.suggest_identifier(
                scheme.primitive_name, list(self.import_namespace.keys())
            )
            hint = f"did you mean '{suggestion}'?" if suggestion else ""
            print_error(
                scheme,
                f"Primitive {scheme.primitive_name} is not defined",
                self.file_name,
                hint=hint,
            )
        corresponding_primitive = self.import_namespace[scheme.primitive_name]
        if not isinstance(corresponding_primitive, frog_ast.Primitive):
            print_error(
                scheme, f"{scheme.primitive_name} is not a primitive", self.file_name
            )
            return
        scheme_errors = _check_scheme_against_primitive(scheme, corresponding_primitive)
        for err in scheme_errors:
            print_error(
                scheme,
                f"Scheme {scheme.name} does not correctly implement primitive "
                f"{scheme.primitive_name}: {err}",
                self.file_name,
            )

    def visit_parameter(self, param: frog_ast.Parameter) -> None:
        self.in_parameter_type = True
        super().visit_parameter(param)

    def leave_parameter(self, _: frog_ast.Parameter) -> None:
        self.in_parameter_type = False

    def visit_game(self, game: frog_ast.Game) -> None:
        super().visit_game(game)
        # super() registered the game's name, then opened the body's scope.
        self.game_types.append((self.variable_type_map_stack[-2][game.name], game))
        self.enclosing_game = game

    def leave_game(self, game: frog_ast.Game) -> None:
        super().leave_game(game)
        self.enclosing_game = None

    def visit_reduction(self, reduction: frog_ast.Reduction) -> None:
        super().visit_reduction(reduction)
        self.game_types.append(
            (self.variable_type_map_stack[-2][reduction.name], reduction)
        )
        self.enclosing_game = reduction

    def leave_reduction(self, reduction: frog_ast.Reduction) -> None:
        super().leave_reduction(reduction)
        self.enclosing_game = None

    def _denoted_game(self, node: frog_ast.Expression) -> Optional[str]:
        """The kind of game ``node`` names ("game" or "reduction"), if any.

        ``node`` names a game when it is the name of a game or reduction this
        walk has entered (``G``, ``G(a)``; no inner binding shadowing it) or
        a game pair (``P``, ``P(a)``, ``P(a).Left``).
        """
        name: Optional[str] = None
        if isinstance(node, frog_ast.ConcreteGame):
            return "game"
        if isinstance(node, (frog_ast.Variable, frog_ast.ParameterizedGame)):
            name = node.name
        if name is None:
            return None
        the_type = self.get_type(name)
        if isinstance(the_type, list):
            return "game"
        for game_type, game in self.game_types:
            if the_type is game_type:
                return "reduction" if isinstance(game, frog_ast.Reduction) else "game"
        return None

    def visit_func_call(self, func_call: frog_ast.FuncCall) -> None:
        # A game or reduction may not call a game's methods: neither its own
        # (`G.M()` inside G, or a reduction's own oracle) nor another game's.
        # The engine resolves no such call, so it treated one as a
        # side-effect-free opaque call and dropped it.
        if self.enclosing_game is None:
            return
        func = func_call.func
        target: frog_ast.Expression
        if isinstance(func, frog_ast.FieldAccess):
            target, method_name = func.the_object, func.name
        elif isinstance(func, frog_ast.ConcreteGame):
            target, method_name = func.game, func.which
        else:
            return
        base = target
        while isinstance(base, frog_ast.FieldAccess):
            base = base.the_object
        target_kind = self._denoted_game(base)
        if target_kind is None:
            return
        enclosing = self.enclosing_game
        kind = "Reduction" if isinstance(enclosing, frog_ast.Reduction) else "Game"
        target_name = (
            target.name
            if isinstance(target, (frog_ast.Variable, frog_ast.ParameterizedGame))
            else str(target)
        )
        hint = (
            "a game or reduction may call the methods of primitives and "
            "schemes (and a reduction those of its challenger), not the "
            "methods of a game; write the method's body inline instead"
        )
        if target is base and target_name == enclosing.name:
            print_error(
                func_call,
                f"{kind} '{enclosing.name}' may not call its own method "
                f"'{method_name}': a {kind.lower()} may not call its own methods",
                self.file_name,
                hint=hint,
            )
        print_error(
            func_call,
            f"{kind} '{enclosing.name}' may not call method '{method_name}' "
            f"of {target_kind} '{target_name}'",
            self.file_name,
            hint=hint,
        )

    def _check_game_field_read(self, field_access: frog_ast.FieldAccess) -> None:
        # A game or reduction may not read a field through a game's name,
        # its own included (`G.c` inside G). The engine read `G.c` as one
        # fixed value rather than as the field `c`, so `a == G.c` after a
        # write to `c` was folded to true (F-426).
        if self.enclosing_game is None:
            return
        target = field_access.the_object
        target_kind = self._denoted_game(target)
        if target_kind is None:
            return
        enclosing = self.enclosing_game
        kind = "Reduction" if isinstance(enclosing, frog_ast.Reduction) else "Game"
        if isinstance(target, (frog_ast.Variable, frog_ast.ParameterizedGame)):
            target_name = target.name
            own = target_name == enclosing.name
        else:
            target_name, own = str(target), False
        if own:
            print_error(
                field_access,
                f"{kind} '{enclosing.name}' may not read its own field "
                f"'{field_access.name}' as '{field_access}'",
                self.file_name,
                hint=f"read the field by its name alone: '{field_access.name}'",
            )
        print_error(
            field_access,
            f"{kind} '{enclosing.name}' may not read field '{field_access.name}' "
            f"of {target_kind} '{target_name}'",
            self.file_name,
            hint=(
                "a game or reduction may read the members of primitives and "
                "schemes, not the fields of a game"
            ),
        )

    def _check_assignment_target(
        self, statement: frog_ast.Statement, target: frog_ast.Expression
    ) -> None:
        # The target of an assignment or sample is a variable, or an element
        # a[i] / M[k] of one, at any depth. A member access (`M.keys`, a
        # scheme's field `E.x`, `G.generator`) is read-only: the engine reads
        # a write to `M.keys` as no write to `M`.
        node = target
        while isinstance(node, frog_ast.ArrayAccess):
            node = node.the_array
        if isinstance(node, frog_ast.FieldAccess):
            print_error(
                statement,
                f"Cannot assign to '{target}': '{node}' is a member access, "
                "and members are read-only",
                self.file_name,
                hint=(
                    "the target of an assignment or sample must be a "
                    "variable or an element (a[i], M[k]) of one"
                ),
            )

    def visit_assignment(self, assignment: frog_ast.Assignment) -> None:
        self._check_assignment_target(assignment, assignment.var)
        if assignment.the_type is not None:
            self.defining_variable = assignment.var

    def leave_assignment(self, assignment: frog_ast.Assignment) -> None:
        super().leave_assignment(assignment)
        self.defining_variable = None

    def visit_sample(self, sample: frog_ast.Sample) -> None:
        self._check_assignment_target(sample, sample.var)
        if sample.the_type is not None:
            self.defining_variable = sample.var

    def leave_sample(self, sample: frog_ast.Sample) -> None:
        super().leave_sample(sample)
        self.defining_variable = None

    def visit_unique_sample(self, unique_sample: frog_ast.UniqueSample) -> None:
        self._check_assignment_target(unique_sample, unique_sample.var)
        self.defining_variable = unique_sample.var

    def leave_unique_sample(self, unique_sample: frog_ast.UniqueSample) -> None:
        super().leave_unique_sample(unique_sample)
        self.defining_variable = None

    def visit_variable(self, var: frog_ast.Variable) -> None:
        if self.in_field_access or self.defining_variable is var:
            return
        # Check for valid!
        the_type = self.get_type(var.name)
        if the_type is None:
            if self.in_parameter_type:
                type_hint = _suggestions.suggest_type(var.name)
                if type_hint:
                    suffix = (
                        " (type names are capitalized in FrogLang)"
                        if var.name == var.name.lower()
                        else ""
                    )
                    print_error(
                        var,
                        f"Type '{var.name}' is not defined",
                        self.file_name,
                        hint=f"did you mean '{type_hint}'?{suffix}",
                    )
                else:
                    all_type_names = self._gather_type_names()
                    suggestion = _suggestions.suggest_identifier(
                        var.name, all_type_names
                    )
                    hint = f"did you mean '{suggestion}'?" if suggestion else ""
                    print_error(
                        var,
                        f"Type '{var.name}' is not defined; "
                        f"check that it is imported",
                        self.file_name,
                        hint=hint,
                    )
            else:
                qualified_suggestions = self._find_qualified_names(var.name)
                if qualified_suggestions:
                    suggestions_str = " or ".join(
                        f"'{s}'" for s in qualified_suggestions
                    )
                    print_error(
                        var,
                        f"Variable '{var.name}' is not defined."
                        f" Did you mean {suggestions_str}?",
                        self.file_name,
                    )
                else:
                    all_names = self._gather_variable_names()
                    suggestion = _suggestions.suggest_identifier(var.name, all_names)
                    hint = f"did you mean '{suggestion}'?" if suggestion else ""
                    print_error(
                        var,
                        f"Variable '{var.name}' is not defined",
                        self.file_name,
                        hint=hint,
                    )

    def _find_qualified_names(self, field_name: str) -> list[str]:
        """Search scope for InstantiableTypes that have a member matching field_name."""
        results: list[str] = []
        for scope in self.variable_type_map_stack:
            for var_name, var_type in scope.items():
                if (
                    isinstance(var_type, visitors.InstantiableType)
                    and field_name in var_type.members
                ):
                    results.append(f"{var_name}.{field_name}")
        return results

    def _gather_variable_names(self) -> list[str]:
        """Collect all variable names currently in scope."""
        names: list[str] = []
        for scope in self.variable_type_map_stack:
            names.extend(scope.keys())
        return names

    def _gather_type_names(self) -> list[str]:
        """Collect all type/import names currently in scope."""
        names: list[str] = []
        for scope in self.variable_type_map_stack:
            names.extend(scope.keys())
        names.extend(self.import_namespace.keys())
        return names

    def visit_parameterized_game(
        self, parameterized_game: frog_ast.ParameterizedGame
    ) -> None:
        the_type = self.get_type(parameterized_game.name)
        if the_type is None:
            all_names = self._gather_type_names()
            suggestion = _suggestions.suggest_identifier(
                parameterized_game.name, all_names
            )
            hint = f"did you mean '{suggestion}'?" if suggestion else ""
            print_error(
                parameterized_game,
                f"Game {parameterized_game.name} is not defined",
                self.file_name,
                hint=hint,
            )

    def leave_concrete_game(self, concrete_game: frog_ast.ConcreteGame) -> None:
        if concrete_game.game.name not in self.import_namespace:
            print_error(
                concrete_game,
                f"Game {concrete_game.game.name} not found",
                self.file_name,
            )
        game_file = self.get_type(concrete_game.game.name)
        if not isinstance(game_file, list):
            print_error(
                concrete_game, f"{concrete_game} does not correspond to a game file"
            )
            return

        if not [
            game
            for game in game_file
            if isinstance(game, visitors.InstantiableType)
            and game.name == concrete_game.which
        ]:
            print_error(
                concrete_game,
                f"Game {concrete_game.which} is not found in {concrete_game.game.name}",
                self.file_name,
            )

    def visit_field_access(self, _: frog_ast.FieldAccess) -> None:
        self.in_field_access = True

    def leave_field_access(self, field_access: frog_ast.FieldAccess) -> None:
        self.in_field_access = False
        name: str
        if not isinstance(
            field_access.the_object,
            (frog_ast.Variable, frog_ast.ParameterizedGame, frog_ast.ConcreteGame),
        ):
            print_error(
                field_access,
                f"Field access {field_access} not understood",
                self.file_name,
            )
            return
        self._check_game_field_read(field_access)
        if isinstance(field_access.the_object, frog_ast.ConcreteGame):
            name = field_access.the_object.game.name
        else:
            name = field_access.the_object.name

        the_type = self.get_type(name)

        if isinstance(the_type, list):
            assert isinstance(field_access.the_object, frog_ast.ConcreteGame)
            assert isinstance(the_type[0], visitors.InstantiableType)
            the_type = (
                the_type[0]
                if field_access.the_object.which == the_type[0].name
                else the_type[1]
            )

        if isinstance(the_type, frog_ast.FunctionType):
            if field_access.name != "domain":
                print_error(
                    field_access,
                    f"Function has no field '{field_access.name}'"
                    " (only 'domain' is available)",
                    self.file_name,
                )
            return

        if isinstance(the_type, frog_ast.GroupType):
            if field_access.name not in ("generator", "order", "identity"):
                print_error(
                    field_access,
                    f"Group has no field '{field_access.name}'"
                    " (only 'generator', 'order', and 'identity' are available)",
                    self.file_name,
                )
            return

        if isinstance(the_type, frog_ast.MapType):
            if field_access.name not in ("keys", "values", "entries"):
                suggestion = _suggestions.suggest_identifier(
                    field_access.name, ["keys", "values", "entries"]
                )
                hint = f"did you mean '{suggestion}'?" if suggestion else ""
                print_error(
                    field_access,
                    f"Map has no field '{field_access.name}'"
                    " (only 'keys', 'values', and 'entries' are available)",
                    self.file_name,
                    hint=hint,
                )
            return

        if not isinstance(the_type, visitors.InstantiableType):
            print_error(
                field_access,
                f"{field_access.the_object} is not a primitive, scheme, or Game",
                self.file_name,
            )
            return

        if field_access.name not in the_type.members.keys():
            suggestion = _suggestions.suggest_identifier(
                field_access.name, list(the_type.members.keys())
            )
            hint = f"did you mean '{suggestion}'?" if suggestion else ""
            print_error(
                field_access,
                f"{field_access.name} is not a property of {field_access.the_object}",
                self.file_name,
                hint=hint,
            )


def check_proof_well_formed(
    proof: frog_ast.ProofFile,
    file_name: str,
    import_namespace: dict[str, frog_ast.Root | frog_ast.Game],
    file_name_mapping: dict[str, str],
) -> None:
    type_check_visitor = CheckTypeVisitor(
        import_namespace, file_name, file_name_mapping
    )
    for let in proof.lets:
        if let.name in proof.sampled_let_names:
            # Sampled let entries must have FunctionType
            if not isinstance(let.type, frog_ast.FunctionType):
                print_error(
                    let,
                    f"only Function types can be sampled in let blocks, "
                    f"got {let.type}",
                    file_name,
                )
        # Always visit to register the type in the checker's scope
        type_check_visitor.visit(let)
        if let.name in proof.sampled_let_names:
            type_check_visitor.check_sampled_let(let)
    # A let: value is a constant (ruling Q13), read as its expression at
    # every use, so a value that makes a non-deterministic call is
    # ill-formed: each use would make the call again (F-389, F-395).
    for let in proof_engine.nondeterministic_let_values(
        proof.lets, proof.sampled_let_names, import_namespace
    ):
        assert let.value is not None
        print_error(
            let,
            str(proof_engine.UnsupportedLetEntryError(let.name, let.value)),
            file_name,
        )
    for assumption in proof.assumptions:
        type_check_visitor.visit(frog_ast.notion_game(assumption))
    for lemma in proof.lemmas:
        type_check_visitor.visit(frog_ast.notion_game(lemma.game))
        lemma_path = os.path.join(os.path.dirname(file_name), lemma.proof_path)
        if not os.path.isfile(lemma_path):
            print_error(
                lemma.game,
                f"lemma proof file not found: '{lemma.proof_path}'",
                file_name,
            )
            raise FailedTypeCheck()

    type_check_visitor.visit(frog_ast.notion_game(proof.theorem))
    _check_event_notions(proof, import_namespace, file_name)
    if isinstance(proof.theorem, frog_ast.EventTheorem):
        if proof.theorem.at_initialize:
            type_check_visitor.stripped_adversaries.add(proof.theorem.game.name)

    for req in proof.requirements:
        type_check_visitor.visit(req.target)
        target_type = type_check_visitor.get_type_from_ast(req.target)
        if req.kind == "prime":
            if not isinstance(target_type, frog_ast.IntType):
                print_error(
                    req,
                    f"`is prime` requires an integer-typed target, "
                    f"got {_format_type(target_type)}",
                    file_name,
                )
        else:
            print_error(
                req,
                f"unknown structural predicate: `{req.kind}`",
                file_name,
            )

    for helper in proof.helpers:
        import_namespace[helper.name] = helper
    _check_reduction_placement(proof, import_namespace, file_name)
    _check_upto_hops(proof, import_namespace, file_name)
    if isinstance(proof.theorem, frog_ast.EventTheorem):
        _check_event_chain(proof, proof.theorem, file_name)
    for step in proof.steps:
        type_check_visitor.visit(step)


def _event_notions(proof: frog_ast.ProofFile) -> list[frog_ast.EventTheorem]:
    notions: list[frog_ast.Notion] = [
        *proof.assumptions,
        *(lemma.game for lemma in proof.lemmas),
        proof.theorem,
    ]
    return [n for n in notions if isinstance(n, frog_ast.EventTheorem)]


def _check_event_notions(
    proof: frog_ast.ProofFile,
    import_namespace: dict[str, frog_ast.Root | frog_ast.Game],
    file_name: str,
) -> None:
    """E1 (and the pair half of E4) on every event, plus the both-routes rule."""
    for event in _event_notions(proof):
        pair = import_namespace.get(event.game.name)
        if not isinstance(pair, frog_ast.GameFile):
            print_error(
                event, f"{event.game.name} is not an imported game pair", file_name
            )
            return
        for game in pair.games:
            err = upto.check_flag_field(game, event.flag)
            if err is not None:
                print_error(event, f"{event}: {err}", file_name)
            if event.at_initialize:
                _check_initialize_event_game(event, game, file_name)
    plain = {
        str(notion): notion
        for notion in proof.assumptions
        if isinstance(notion, frog_ast.ParameterizedGame)
    }
    for event in _event_notions(proof):
        if event is proof.theorem:
            continue
        clash = plain.get(str(event.game))
        if clash is not None:
            print_error(
                clash,
                f"{event.game} is assumed directly (line {clash.line_num}) and"
                f" '{event}' is also in scope (line {event.line_num}); use one"
                f" route, not both",
                file_name,
            )


def _check_initialize_event_game(
    event: frog_ast.EventTheorem, game: frog_ast.Game, file_name: str
) -> None:
    """E4, pair half: flag raised only in an argument-free Initialize."""
    if not upto.raised_only_in_initialize(game, event.flag):
        print_error(
            event,
            f"{event}: {game.name} raises `{event.flag}` outside Initialize; the"
            f" `at Initialize` form requires it to be raised only in Initialize",
            file_name,
        )
    if not game.has_method("Initialize"):
        print_error(event, f"{event}: {game.name} has no Initialize", file_name)
    init = game.get_method("Initialize")
    if init.signature.parameters:
        print_error(
            event,
            f"{event}: {game.name}.Initialize must take no parameters",
            file_name,
        )
    body = list(init.block.statements)
    if body and isinstance(body[-1], frog_ast.ReturnStatement):
        body = body[:-1]
    if visitors.SearchVisitor(
        lambda node: isinstance(node, frog_ast.ReturnStatement)
    ).visit(frog_ast.Block(body)):
        print_error(
            event,
            f"{event}: {game.name}.Initialize has an early return; the"
            f" `at Initialize` form needs it to return only as its last statement",
            file_name,
        )


def _check_upto_hops(
    proof: frog_ast.ProofFile,
    import_namespace: dict[str, frog_ast.Root | frog_ast.Game],
    file_name: str,
) -> None:
    """Run the identical-until-bad side condition at every upto hop.

    A side flip over a pair with an event in scope is an upto hop; checking
    the pair here, and not only in `prove`, lets `check` and the LSP report a
    pair that is not identical until its flag while the proof is edited.
    """
    events = {
        str(n.game): n
        for n in [*proof.assumptions, *(lemma.game for lemma in proof.lemmas)]
        if isinstance(n, frog_ast.EventTheorem)
    }
    if not events:
        return
    game_steps = [s for s in proof.steps if isinstance(s, frog_ast.Step)]
    for current, following in zip(game_steps, game_steps[1:]):
        flip = advantage.side_flip_game(current, following)
        event = events.get(str(flip)) if flip is not None else None
        if event is None:
            continue
        pair = import_namespace.get(event.game.name)
        if not isinstance(pair, frog_ast.GameFile):
            continue
        err = upto.identical_until_bad(pair, event.flag)
        if err is not None:
            print_error(
                following,
                f"{event.game.name} is not identical until {event.flag}: {err}",
                file_name,
            )


def _check_reduction_placement(
    proof: frog_ast.ProofFile,
    import_namespace: dict[str, frog_ast.Root | frog_ast.Game],
    file_name: str,
) -> None:
    for helper in proof.helpers:
        if isinstance(helper, frog_ast.Reduction):
            # Both games of a pair have the same methods (checked earlier).
            challenger = import_namespace.get(helper.to_use.name)
            has_initialize = isinstance(challenger, frog_ast.GameFile) and any(
                game.has_method("Initialize") for game in challenger.games
            )
            message = upto.check_challenger_init_placement(helper, has_initialize)
            if message is not None:
                print_error(helper, message, file_name)


def _check_event_chain(
    proof: frog_ast.ProofFile, event: frog_ast.EventTheorem, file_name: str
) -> None:
    """E2-E4 on the games list and helpers of an event theorem's proof."""
    first = proof.steps[0]
    if not (
        isinstance(first, frog_ast.Step)
        and first.reduction is None
        and isinstance(first.challenger, frog_ast.ConcreteGame)
        and first.challenger.game == event.game
    ):
        print_error(
            first,
            f"the first step must be a side of {event.game} (theorem '{event}')",
            file_name,
        )
    for step in proof.steps:
        if isinstance(step, frog_ast.Induction):
            print_error(step, "induction is not supported in an event proof", file_name)
        if not isinstance(step, frog_ast.Step):
            continue
        if step.adversary != event.game:
            print_error(
                step,
                f"every step of this event proof must be played against"
                f" {event.game}.Adversary",
                file_name,
            )
        if step is first:
            continue
        uses_pair = (
            isinstance(step.challenger, frog_ast.ConcreteGame)
            and step.challenger.game.name == event.game.name
        ) or (
            isinstance(step.challenger, frog_ast.ParameterizedGame)
            and step.challenger.name == event.game.name
        )
        if uses_pair:
            print_error(
                step,
                f"{event.game.name} may appear only as the first step of the"
                f" proof of '{event}'",
                file_name,
            )
    for helper in proof.helpers:
        kind = "reduction" if isinstance(helper, frog_ast.Reduction) else "game"
        field = next((f for f in helper.fields if f.name == event.flag), None)
        if field is None or not isinstance(field.type, frog_ast.BoolType):
            print_error(
                helper,
                f"{kind} {helper.name} in the proof of '{event}' must declare"
                f" `Bool {event.flag}`; the engine observes it as the event",
                file_name,
            )
        if event.at_initialize and [m.signature.name for m in helper.methods] != [
            "Initialize"
        ]:
            print_error(
                helper,
                f"{kind} {helper.name} in the proof of '{event}' must define"
                f" only Initialize (the `at Initialize` game has no other oracle)",
                file_name,
            )


def _format_type(t: PossibleType) -> str:
    """Format a PossibleType for display in error messages."""
    if isinstance(t, list):
        return "[" + ", ".join(str(item) for item in t) + "]"
    return str(t)


def _truncate_expr(expr: object, max_len: int = 60) -> str:
    """Truncate an expression's string representation for error messages."""
    s = str(expr)
    if len(s) <= max_len:
        return s
    return s[: max_len - 3] + "..."


def print_error(
    location: frog_ast.ASTNode,
    message: str,
    file_name: str = "Unknown",
    hint: str = "",
) -> None:
    line, col = location.line_num, location.column_num
    loc = file_name
    if line >= 0:
        loc += f":{line}:{col}"
    print(f"{loc}: error: {message}", file=sys.stderr)
    if file_name != "Unknown" and os.path.isfile(file_name) and line >= 1:
        try:
            with open(file_name, encoding="utf-8") as f:
                lines = f.readlines()
            if line <= len(lines):
                src = lines[line - 1].rstrip()
                caret = " " * col + "^"
                print(src, file=sys.stderr)
                print(caret, file=sys.stderr)
        except OSError:
            pass
    if hint:
        print(f"  hint: {hint}", file=sys.stderr)
    raise FailedTypeCheck()


def _types_comparable(left_type: PossibleType, right_type: PossibleType) -> bool:
    """Check if two types can be compared with == or !=.

    Allows T == T, T? == None, None == T?, T == T?, and T? == T.
    """
    if left_type == right_type:
        return True
    # T? == None or None == T?
    if isinstance(left_type, frog_ast.OptionalType) and isinstance(
        right_type, frog_ast.NoneExpression
    ):
        return True
    if isinstance(right_type, frog_ast.OptionalType) and isinstance(
        left_type, frog_ast.NoneExpression
    ):
        return True
    # T == T? or T? == T
    left_base = (
        left_type.the_type
        if isinstance(left_type, frog_ast.OptionalType)
        else left_type
    )
    right_base = (
        right_type.the_type
        if isinstance(right_type, frog_ast.OptionalType)
        else right_type
    )
    if left_base == right_base:
        return True
    # Two abstract type variables — needed for requires clauses like
    # S.Message == S.Ciphertext
    if isinstance(left_type, frog_ast.Variable) and isinstance(
        right_type, frog_ast.Variable
    ):
        return True
    # Abstract type variable compared with a concrete set-like type — needed
    # for requires clauses like E.Key == BitString<n>
    if isinstance(left_type, frog_ast.Variable) and isinstance(
        right_type, (frog_ast.BitStringType, frog_ast.ModIntType, frog_ast.SetType)
    ):
        return True
    if isinstance(right_type, frog_ast.Variable) and isinstance(
        left_type, (frog_ast.BitStringType, frog_ast.ModIntType, frog_ast.SetType)
    ):
        return True
    return False


def _extract_null_check_variable(
    condition: frog_ast.Expression,
    operator: frog_ast.BinaryOperators,
) -> Optional[str]:
    """If condition is `x == None` (or `!=`), return x's variable name."""
    if not isinstance(condition, frog_ast.BinaryOperation):
        return None
    if condition.operator != operator:
        return None
    if isinstance(condition.left_expression, frog_ast.Variable) and isinstance(
        condition.right_expression, frog_ast.NoneExpression
    ):
        return condition.left_expression.name
    if isinstance(condition.right_expression, frog_ast.Variable) and isinstance(
        condition.left_expression, frog_ast.NoneExpression
    ):
        return condition.right_expression.name
    return None


def _block_always_returns(block: frog_ast.Block) -> bool:
    """Check if a block always returns (last statement is a return)."""
    if not block.statements:
        return False
    return isinstance(block.statements[-1], frog_ast.ReturnStatement)


def _type_children(the_type: frog_ast.ASTNode) -> list[frog_ast.ASTNode]:
    """The types *the_type* is built from: the components of a product (or
    of a tuple of types), the element type of a set, array or optional, a
    map's key and value types, a function's domain and range. A length,
    modulus, size or group is an expression and is not listed."""
    if isinstance(the_type, frog_ast.ProductType):
        return list(the_type.types)
    if isinstance(the_type, frog_ast.Tuple):
        return list(the_type.values)
    if isinstance(the_type, frog_ast.OptionalType):
        return [the_type.the_type]
    if isinstance(the_type, frog_ast.SetType):
        return [] if the_type.parameterization is None else [the_type.parameterization]
    if isinstance(the_type, frog_ast.MapType):
        return [the_type.key_type, the_type.value_type]
    if isinstance(the_type, frog_ast.ArrayType):
        return [the_type.element_type]
    if isinstance(the_type, frog_ast.FunctionType):
        return [the_type.domain_type, the_type.range_type]
    return []


def _type_leaves(the_type: frog_ast.ASTNode) -> list[frog_ast.ASTNode]:
    """The names (``Variable`` or ``FieldAccess``) *the_type* is built from,
    outside lengths, moduli, sizes and groups (F-423)."""
    if isinstance(the_type, (frog_ast.Variable, frog_ast.FieldAccess)):
        return [the_type]
    leaves: list[frog_ast.ASTNode] = []
    for child in _type_children(the_type):
        leaves.extend(_type_leaves(child))
    return leaves


def _holds_optional(the_type: PossibleType | frog_ast.ASTNode) -> bool:
    """True if *the_type* is, or is built from, an optional type or None."""
    if isinstance(the_type, (frog_ast.OptionalType, frog_ast.NoneExpression)):
        return True
    if not isinstance(the_type, frog_ast.ASTNode):
        return False
    return any(_holds_optional(child) for child in _type_children(the_type))


def _extract_subsets_pairs(
    instantiated_scheme: frog_ast.Instantiable,
) -> list[tuple[PossibleType, PossibleType]]:
    """Extract type-equality pairs from ``==`` constraints in requires clauses.

    Only ``==`` constraints are used: they guarantee the two types represent
    the same set, so normalizing one to the other preserves sampling
    distributions.  ``subsets`` constraints are excluded because if A ⊊ B,
    replacing ``x <- A`` with ``x <- B`` would change the distribution.
    """
    pairs: list[tuple[PossibleType, PossibleType]] = []
    if not isinstance(instantiated_scheme, frog_ast.Scheme):
        return pairs
    for req in instantiated_scheme.requirements:
        if (
            isinstance(req, frog_ast.BinaryOperation)
            and req.operator == frog_ast.BinaryOperators.EQUALS
        ):
            if isinstance(req.left_expression, frog_ast.Type) and isinstance(
                req.right_expression, frog_ast.Type
            ):
                pairs.append((req.left_expression, req.right_expression))
    return pairs


class CheckTypeVisitor(VariableTypeVisitor):
    # pylint: disable=too-many-positional-arguments,too-many-arguments
    def __init__(
        self,
        import_namespace: dict[str, frog_ast.Root | frog_ast.Game],
        file_name: str,
        file_name_mapping: dict[str, str],
        variable_type_map_stack: VariableTypeMapStackType = None,
        field_value_map: Optional[frog_ast.Namespace] = None,
        subsets_pairs: Optional[list[tuple[PossibleType, PossibleType]]] = None,
    ) -> None:
        super().__init__(import_namespace, variable_type_map_stack, field_value_map)
        self.import_namespace = import_namespace
        # Games whose adversary interface is stripped to `Initialize` alone:
        # the game of an `event f of P(a) at Initialize` theorem.
        self.stripped_adversaries: set[str] = set()
        self.ast_type_map = frog_ast.ASTMap[PossibleType]()
        self.file_name = file_name
        self.file_name_mapping = file_name_mapping
        self.subsets_pairs: list[tuple[PossibleType, PossibleType]] = (
            subsets_pairs if subsets_pairs is not None else []
        )
        # Expression-level equality constraints from `requires e1 == e2;`
        # where e1 and e2 are numeric expressions (e.g. `F.in == 1`).  These
        # feed into the SymPy substitution dictionary used by compare_types
        # to unify concrete BitString<n> against BitString<symbol> when a
        # constraint pins the symbol to a concrete value.
        self.expression_equality_pairs: list[
            tuple[frog_ast.Expression, frog_ast.Expression]
        ] = []
        self._instantiation_cache: dict[
            tuple[str, tuple[str, ...], tuple[str, ...]], frog_ast.Instantiable
        ] = {}

    def result(self) -> None:
        return None

    def _resolve_type_alias(
        self, t: PossibleType, _seen: frozenset[str] | None = None
    ) -> PossibleType:
        """Resolve Variable and FieldAccess types through known aliases."""
        if _seen is None:
            _seen = frozenset()
        if isinstance(t, frog_ast.Variable):
            if t.name in self.instantiation_namespace:
                if t.name in _seen:
                    return t  # Avoid infinite recursion on self-referencing aliases
                resolved = self.instantiation_namespace[t.name]
                if isinstance(resolved, frog_ast.Type):
                    # Recursively resolve in case the alias is itself a FieldAccess
                    return self._resolve_type_alias(resolved, _seen | {t.name})
            # Also resolve through the variable type map (game/scheme parameters)
            if t.name not in _seen:
                var_type = self.get_type(t.name)
                if var_type is not None and isinstance(var_type, frog_ast.Type):
                    return self._resolve_type_alias(var_type, _seen | {t.name})
        if isinstance(t, frog_ast.FieldAccess) and isinstance(
            t.the_object, frog_ast.Variable
        ):
            obj_type = self.get_type(t.the_object.name)
            if isinstance(obj_type, visitors.InstantiableType):
                member = obj_type.members.get(t.name)
                if member is not None:
                    return self._resolve_type_alias(member, _seen)  # type: ignore[arg-type]
        if isinstance(t, frog_ast.ProductType):
            resolved_types: list[frog_ast.Type] = []
            for sub in t.types:
                resolved_sub = self._resolve_type_alias(sub, _seen)
                if isinstance(resolved_sub, frog_ast.Type):
                    resolved_types.append(resolved_sub)
                else:
                    resolved_types.append(sub)
            return frog_ast.ProductType(resolved_types)
        # Tuple-of-types can appear in type positions after parameter
        # substitution (e.g., Set D = [T1, T2] parsed as Tuple in
        # expression position).  Resolve elements and normalize to
        # ProductType so FieldAccess aliases inside are resolved.
        if isinstance(t, frog_ast.Tuple) and all(
            isinstance(v, frog_ast.Type) for v in t.values
        ):
            resolved_types_t: list[frog_ast.Type] = []
            for sub in t.values:
                resolved_sub = self._resolve_type_alias(sub, _seen)
                if isinstance(resolved_sub, frog_ast.Type):
                    resolved_types_t.append(resolved_sub)
                else:
                    assert isinstance(sub, frog_ast.Type)
                    resolved_types_t.append(sub)
            return frog_ast.ProductType(resolved_types_t)
        if isinstance(t, frog_ast.OptionalType):
            resolved_inner = self._resolve_type_alias(t.the_type, _seen)
            if isinstance(resolved_inner, frog_ast.Type):
                return frog_ast.OptionalType(resolved_inner)
        if isinstance(t, frog_ast.ArrayType):
            resolved_elem = self._resolve_type_alias(t.element_type, _seen)
            if isinstance(resolved_elem, frog_ast.Type):
                return frog_ast.ArrayType(resolved_elem, t.count)
        if isinstance(t, frog_ast.FunctionType):
            resolved_domain = self._resolve_type_alias(t.domain_type, _seen)
            resolved_range = self._resolve_type_alias(t.range_type, _seen)
            if isinstance(resolved_domain, frog_ast.Type) or isinstance(
                resolved_range, frog_ast.Type
            ):
                return frog_ast.FunctionType(
                    (
                        resolved_domain
                        if isinstance(resolved_domain, frog_ast.Type)
                        else t.domain_type
                    ),
                    (
                        resolved_range
                        if isinstance(resolved_range, frog_ast.Type)
                        else t.range_type
                    ),
                )
        if isinstance(t, frog_ast.MapType):
            resolved_key = self._resolve_type_alias(t.key_type, _seen)
            resolved_value = self._resolve_type_alias(t.value_type, _seen)
            if isinstance(resolved_key, frog_ast.Type) or isinstance(
                resolved_value, frog_ast.Type
            ):
                return frog_ast.MapType(
                    (
                        resolved_key
                        if isinstance(resolved_key, frog_ast.Type)
                        else t.key_type
                    ),
                    (
                        resolved_value
                        if isinstance(resolved_value, frog_ast.Type)
                        else t.value_type
                    ),
                )
        return t

    def _normalize_bitstring_params(self, t: PossibleType) -> PossibleType:
        """Normalize BitString parameterizations.

        Replaces FieldAccess expressions (like G.lambda) with the field's
        internal Variable name (like lambda). Uses both requires equality
        constraints and direct Int field lookups.
        """
        if isinstance(t, frog_ast.ProductType):
            normalized = [self._normalize_bitstring_params(sub) for sub in t.types]
            if any(n is not orig for n, orig in zip(normalized, t.types)):
                return frog_ast.ProductType(
                    [
                        n if isinstance(n, frog_ast.Type) else orig
                        for n, orig in zip(normalized, t.types)
                    ]
                )
            return t
        if not isinstance(t, frog_ast.BitStringType) or t.parameterization is None:
            return t
        # Build substitution map: FieldAccess -> Variable
        aliases: dict[str, frog_ast.ASTNode] = {}
        # From requires equality constraints
        for left, right in self.subsets_pairs:
            if isinstance(left, frog_ast.FieldAccess) and isinstance(
                right, frog_ast.Variable
            ):
                aliases[str(left)] = right
            elif isinstance(right, frog_ast.FieldAccess) and isinstance(
                left, frog_ast.Variable
            ):
                aliases[str(right)] = left
        # From InstantiableType Int fields: G.lambda -> Variable("lambda")
        self._collect_field_access_aliases(t.parameterization, aliases)
        if not aliases:
            return t
        new_param = self._substitute_expr(copy.deepcopy(t.parameterization), aliases)
        if isinstance(new_param, frog_ast.Expression):
            return frog_ast.BitStringType(new_param)
        return t

    def _collect_field_access_aliases(
        self, expr: frog_ast.ASTNode, aliases: dict[str, frog_ast.ASTNode]
    ) -> None:
        """Collect FieldAccess -> Variable aliases from Int fields."""
        if isinstance(expr, frog_ast.FieldAccess) and isinstance(
            expr.the_object, frog_ast.Variable
        ):
            obj_type = self.get_type(expr.the_object.name)
            if isinstance(obj_type, visitors.InstantiableType):
                member_val = obj_type.members.get(expr.name)
                if isinstance(member_val, frog_ast.IntType):
                    aliases[str(expr)] = frog_ast.Variable(expr.name)
        elif isinstance(expr, frog_ast.BinaryOperation):
            self._collect_field_access_aliases(expr.left_expression, aliases)
            self._collect_field_access_aliases(expr.right_expression, aliases)

    @staticmethod
    def _substitute_expr(
        expr: frog_ast.ASTNode, aliases: dict[str, frog_ast.ASTNode]
    ) -> frog_ast.ASTNode:
        """Substitute expression nodes by their string representation."""
        key = str(expr)
        if key in aliases:
            return copy.deepcopy(aliases[key])
        if isinstance(expr, frog_ast.BinaryOperation):
            new_left = CheckTypeVisitor._substitute_expr(expr.left_expression, aliases)
            new_right = CheckTypeVisitor._substitute_expr(
                expr.right_expression, aliases
            )
            if isinstance(new_left, frog_ast.Expression) and isinstance(
                new_right, frog_ast.Expression
            ):
                return frog_ast.BinaryOperation(expr.operator, new_left, new_right)
        return expr

    def _build_sympy_subs(self) -> dict[Symbol, Symbol | int]:
        """Build SymPy substitutions from Int field definitions and requires."""
        subs: dict[Symbol, Symbol | int] = {}
        # From primitive/scheme Int fields: map internal name to qualified name.
        # E.g., if F is a PRF with Int out, add Symbol("out") -> Symbol("F.out")
        # so that bare internal names from return types can be resolved.
        for type_map in self.variable_type_map_stack:
            for name, val in type_map.items():
                if isinstance(val, visitors.InstantiableType):
                    for member_name, member_val in val.members.items():
                        if isinstance(member_val, frog_ast.IntType):
                            qualified = f"{name}.{member_name}"
                            subs[Symbol(member_name)] = Symbol(qualified)
        # From instantiation_namespace Int fields: expand local definitions
        # E.g., "stretch" -> 2 * G.lambda means Symbol("stretch") -> 2*Symbol("G.lambda")
        for ns_name, ns_val in self.instantiation_namespace.items():
            if ns_val is None or not isinstance(ns_val, frog_ast.ASTNode):
                continue  # Skip non-AST values
            # Skip non-numeric type aliases (BitStringType, ProductType, etc.)
            # but keep Variables, FieldAccess, and BinaryOperations that
            # represent numeric/symbolic Int field values.
            if isinstance(
                ns_val,
                (
                    frog_ast.BitStringType,
                    frog_ast.ProductType,
                    frog_ast.SetType,
                    frog_ast.BoolType,
                    frog_ast.OptionalType,
                    frog_ast.ModIntType,
                ),
            ):
                continue
            # For instantiated schemes/primitives, expand each Int field into
            # a qualified symbol mapping: e.g. K's Int field Nss with value
            # kem_nss gives Symbol("K.Nss") -> Symbol("kem_nss"). This lets
            # BitString size expressions written as K.Nss + ... (using a
            # scheme/primitive parameter's field access) canonicalize to the
            # same form as expressions using the concrete let-level Int
            # variables.
            if isinstance(ns_val, (frog_ast.Primitive, frog_ast.Scheme)):
                for nested_field in ns_val.fields:
                    if (
                        isinstance(nested_field.type, frog_ast.IntType)
                        and nested_field.value is not None
                    ):
                        nested_sym = _ast_to_sympy(nested_field.value)
                        if nested_sym is not None:
                            subs[Symbol(f"{ns_name}.{nested_field.name}")] = nested_sym
                continue
            if isinstance(ns_val, frog_ast.Game):
                continue
            sym_val = _ast_to_sympy(ns_val)
            if sym_val is not None:
                subs[Symbol(ns_name)] = sym_val
        # From requires equality pairs (type-level)
        for left, right in self.subsets_pairs:
            if not isinstance(left, frog_ast.ASTNode) or not isinstance(
                right, frog_ast.ASTNode
            ):
                continue
            left_sym = _ast_to_sympy(left)
            right_sym = _ast_to_sympy(right)
            if (
                left_sym is not None
                and right_sym is not None
                and isinstance(left_sym, Symbol)
            ):
                subs[left_sym] = right_sym
        # From requires equality pairs (expression-level, e.g. F.in == 1)
        for left_expr, right_expr in self.expression_equality_pairs:
            left_sym = _ast_to_sympy(left_expr)
            right_sym = _ast_to_sympy(right_expr)
            if left_sym is None or right_sym is None:
                continue
            if isinstance(left_sym, Symbol):
                subs[left_sym] = right_sym
            elif isinstance(right_sym, Symbol):
                subs[right_sym] = left_sym
        return subs

    def check_types(
        self, declared_type: PossibleType, value_type: PossibleType
    ) -> bool:
        """compare_types with subsets constraint and alias awareness."""
        declared_type = self._resolve_type_alias(declared_type)
        value_type = self._resolve_type_alias(value_type)
        # Resolve subsets_pairs through aliases so FieldAccess-based
        # requires constraints match resolved Variable types
        resolved_pairs: list[tuple[PossibleType, PossibleType]] = [
            (self._resolve_type_alias(a), self._resolve_type_alias(b))
            for a, b in self.subsets_pairs
        ]
        # First try with AST-level normalization (handles simple cases
        # like G.lambda -> Variable("lambda") without name collisions)
        norm_declared = self._normalize_bitstring_params(declared_type)
        norm_value = self._normalize_bitstring_params(value_type)
        if compare_types(norm_declared, norm_value, resolved_pairs):
            return True
        # Fall back to SymPy-level substitutions for complex cases
        # (Int field definitions + requires equalities)
        sympy_subs = self._build_sympy_subs()
        return compare_types(declared_type, value_type, resolved_pairs, sympy_subs)

    def print_error(
        self, location: frog_ast.ASTNode, message: str, hint: str = ""
    ) -> None:
        print_error(location, message, self.file_name, hint=hint)

    def _type_alias(self, type_obj: PossibleType) -> str | None:
        """Find a user-facing alias for a resolved type (e.g. 'E.Key' for KS)."""
        if type_obj is None:
            return None
        type_str = str(type_obj)
        for scope in self.variable_type_map_stack:
            for var_name, var_type in scope.items():
                if not isinstance(var_type, visitors.InstantiableType):
                    continue
                for member_name, member_type in var_type.members.items():
                    if str(member_type) == type_str:
                        return f"{var_name}.{member_name}"
        return None

    def _format_type_with_alias(self, type_obj: PossibleType) -> str:
        """Format a type, including its alias if one exists."""
        base = _format_type(type_obj)
        alias = self._type_alias(type_obj)
        if alias and alias != base:
            return f"{base} ({alias})"
        return base

    def get_type_from_ast(self, node: frog_ast.ASTNode) -> PossibleType:
        try:
            result = self.ast_type_map.get(node)
            return self._resolve_type_alias(result)
        except KeyError:
            self.print_error(node, f"Could not determine type of {node}")
            sys.exit(1)

    def _shared_primitive_scheme_checks(
        self, primitive: frog_ast.Primitive | frog_ast.Scheme
    ) -> None:
        method_signatures = (
            primitive.methods
            if isinstance(primitive, frog_ast.Primitive)
            else [method.signature for method in primitive.methods]
        )

        field_names = [field.name for field in primitive.fields]
        if len(field_names) != len(set(field_names)):
            self.print_error(primitive.fields[0], "Duplicated field name")

        method_names = [method.name for method in method_signatures]
        if len(method_names) != len(set(method_names)):
            self.print_error(primitive.methods[0], "Duplicated method name")

    def visit_scheme(self, scheme: frog_ast.Scheme) -> None:
        super().visit_scheme(scheme)
        # Pre-extract equality/subsets pairs from requires clauses so they
        # are available during method body type checking.
        for req in scheme.requirements:
            self._extract_requires_pairs(req, scheme)

    def _optional_requirement_side(
        self, side: frog_ast.Type, scheme: Optional[frog_ast.Scheme]
    ) -> Optional[frog_ast.Type]:
        """The optional type or literal None that *side* of a type
        requirement is, stands for or is built from (``Set<BitString<8>?>``
        included): through the scheme's own ``Set`` aliases (not yet visited
        when the requirements are read), then through ``let:`` and member
        aliases. None otherwise."""
        aliases: dict[str, frog_ast.Type] = {}
        for field in scheme.fields if scheme is not None else []:
            if field.type == frog_ast.SetType() and isinstance(
                field.value, frog_ast.Type
            ):
                aliases[field.name] = field.value
        return self._optional_part(side, aliases, frozenset())

    def _optional_part(
        self,
        node: frog_ast.ASTNode,
        aliases: dict[str, frog_ast.Type],
        seen: frozenset[str],
    ) -> Optional[frog_ast.Type]:
        """The first optional type or None in *node*, read through *aliases*
        and the visitor's aliases, then in the types it is built from."""
        current: PossibleType | frog_ast.ASTNode = node
        while (
            isinstance(current, frog_ast.Variable)
            and current.name in aliases
            and current.name not in seen
        ):
            seen = seen | {current.name}
            current = aliases[current.name]
        resolved = (
            self._resolve_type_alias(current)
            if isinstance(current, frog_ast.Type)
            else current
        )
        for candidate in (current, resolved):
            if isinstance(candidate, (frog_ast.OptionalType, frog_ast.NoneExpression)):
                return candidate
        for candidate in (current, resolved):
            if not isinstance(candidate, frog_ast.ASTNode):
                continue
            for child in _type_children(candidate):
                found = self._optional_part(child, aliases, seen)
                if found is not None:
                    return found
        return None

    def _requirement_value_side(
        self, side: frog_ast.Type, scheme: Optional[frog_ast.Scheme]
    ) -> Optional[tuple[frog_ast.ASTNode, PossibleType]]:
        """A name in *side* of a type requirement that denotes a value other
        than an ``Int``, with its declared type (F-422, F-423). The scheme's
        own parameters and fields are read from the scheme, since they are not
        yet in scope when the requirements are read. An ``Int`` value is let
        through: ``requires G.lambda == lambda;`` relates lengths."""
        params = {p.name: p.type for p in scheme.parameters} if scheme else {}
        fields = {f.name: f.type for f in scheme.fields} if scheme else {}
        for leaf in _type_leaves(side):
            declared: PossibleType = None
            if isinstance(leaf, frog_ast.Variable):
                own = fields.get(leaf.name, params.get(leaf.name))
                if own is not None:
                    declared = None if own == frog_ast.SetType() else own
                elif self.names_a_value(leaf.name):
                    declared = self.get_type(leaf.name)
            else:
                found = self._value_in_type(leaf)
                declared = None if found is None else found[1]
            if declared is not None and not isinstance(declared, frog_ast.IntType):
                return leaf, declared
        return None

    def _value_in_type(
        self, the_type: PossibleType | frog_ast.ASTNode
    ) -> Optional[tuple[frog_ast.ASTNode, PossibleType]]:
        """The first name *the_type* is built from (outside lengths, moduli,
        sizes and groups) that denotes a value, with the value's declared type
        (F-423). A name declared with the bare kind ``Set``, a member alias
        ``E.Key`` and a primitive, scheme or game name are types."""
        if not isinstance(the_type, frog_ast.ASTNode):
            return None
        for leaf in _type_leaves(the_type):
            if isinstance(leaf, frog_ast.Variable):
                if self.names_a_value(leaf.name):
                    return leaf, self.get_type(leaf.name)
            elif isinstance(leaf, frog_ast.FieldAccess) and isinstance(
                leaf.the_object, frog_ast.Variable
            ):
                owner = self.get_type(leaf.the_object.name)
                if isinstance(owner, frog_ast.Type):
                    owner = self._resolve_type_alias(owner)
                if (
                    isinstance(owner, visitors.InstantiableType)
                    and leaf.name in owner.members
                    and leaf.name not in owner.set_aliases
                ):
                    return leaf, owner.members[leaf.name]  # type: ignore[return-value]
        return None

    def _refuse_value_as_type(
        self, location: frog_ast.ASTNode, the_type: PossibleType | frog_ast.ASTNode
    ) -> bool:
        """Refuse a value name where a type is expected (F-423): with
        ``BitString<8>? c``, a parameter ``c y`` would have the type of ``c``,
        while the engine reads ``c`` as an abstract type, whose values are
        never None. True if refused."""
        found = self._value_in_type(the_type)
        if found is None:
            return False
        leaf, declared = found
        self.print_error(location, f"{leaf} is a value of type {declared}, not a type")
        return True

    def _extract_requires_pairs(
        self, expr: frog_ast.Expression, scheme: Optional[frog_ast.Scheme] = None
    ) -> None:
        """Recursively extract pairs from requires expressions."""
        if not isinstance(expr, frog_ast.BinaryOperation):
            return
        if expr.operator == frog_ast.BinaryOperators.AND:
            self._extract_requires_pairs(expr.left_expression, scheme)
            self._extract_requires_pairs(expr.right_expression, scheme)
        elif expr.operator in (
            frog_ast.BinaryOperators.SUBSETS,
            frog_ast.BinaryOperators.EQUALS,
        ):
            left = expr.left_expression
            right = expr.right_expression
            # Value-level equality such as `requires F.in == 1`: at least
            # one operand is a pure Expression (Integer, BinaryOperation,
            # etc.) that is not a Type node.  Record for SymPy substitution
            # in compare_types.  Note: FieldAccess is both an Expression and
            # a Type in the AST hierarchy, so we detect value-level pairs by
            # the presence of a non-Type operand.
            if expr.operator == frog_ast.BinaryOperators.EQUALS and (
                not isinstance(left, frog_ast.Type)
                or not isinstance(right, frog_ast.Type)
            ):
                self.expression_equality_pairs.append((left, right))
                return
            if isinstance(left, frog_ast.Type) and isinstance(right, frog_ast.Type):
                # F-422, F-423: a type requirement relates types. A value name
                # was read as the value's type (`requires se subsets so;` with
                # `so : Set<BitString<8>?>`), with the effect below.
                for side in (left, right):
                    value = self._requirement_value_side(side, scheme)
                    if value is not None:
                        self.print_error(
                            expr,
                            f"The requirement {expr} relates {value[0]}, a value"
                            f" of type {value[1]}: a type requirement relates"
                            " types",
                        )
                        return
                # F-422: a pair makes its two types compatible both ways, so a
                # requirement with an optional side would let a value that may
                # be None into a variable of an abstract set, which the engine
                # reads as never None. Refuse it, and record no pair.
                for side in (left, right):
                    optional = self._optional_requirement_side(side, scheme)
                    if optional is not None:
                        via = f" ({side})" if str(side) != str(optional) else ""
                        self.print_error(
                            expr,
                            f"The requirement {expr} involves the optional type"
                            f" {optional}{via}: a type requirement may not"
                            " involve an optional type",
                        )
                        return
                self.subsets_pairs.append((left, right))
                # Warn when a == constraint has the abstract type on the
                # right, since the type normalizer only fires when the
                # left side resolves to a Variable after instantiation.
                # At the AST level, abstract types appear as FieldAccess
                # (E.Key) or Variable (bare type params), while concrete
                # types are BitStringType, ModIntType, etc.
                # E.g. `requires BitString<n> == E.Key` should be written
                # as `requires E.Key == BitString<n>`.
                if expr.operator == frog_ast.BinaryOperators.EQUALS:
                    left_is_concrete = isinstance(
                        expr.left_expression,
                        (frog_ast.BitStringType, frog_ast.ModIntType),
                    )
                    right_is_abstract = isinstance(
                        expr.right_expression,
                        (frog_ast.Variable, frog_ast.FieldAccess),
                    )
                    if left_is_concrete and right_is_abstract:
                        self.print_error(
                            expr,
                            "In type equality constraints, write the abstract"
                            " type parameter on the left: requires"
                            f" {expr.right_expression}"
                            f" == {expr.left_expression}",
                        )

    def visit_primitive(self, primitive: frog_ast.Primitive) -> None:
        self._shared_primitive_scheme_checks(primitive)

    def leave_scheme(self, scheme: frog_ast.Scheme) -> None:
        self._shared_primitive_scheme_checks(scheme)
        for requirement in scheme.requirements:
            requirement_type = self.get_type_from_ast(requirement)
            if not self.check_types(frog_ast.BoolType(), requirement_type):
                self.print_error(
                    requirement,
                    f"Requirements should evaluate to a boolean type, received {requirement_type}",
                )
        # Check that it implements the expected methods

    def leave_if_statement(self, if_statement: frog_ast.IfStatement) -> None:
        for condition in if_statement.conditions:
            condition_type = self.get_type_from_ast(condition)
            if not self.check_types(frog_ast.BoolType(), condition_type):
                self.print_error(
                    condition, f"Condition has type {condition_type}, expected bool"
                )
        # Null-narrowing: if (x == None) { return ...; } narrows x after the if
        if if_statement.conditions and not if_statement.has_else_block():
            var_name = _extract_null_check_variable(
                if_statement.conditions[0], frog_ast.BinaryOperators.EQUALS
            )
            if var_name is not None and _block_always_returns(if_statement.blocks[0]):
                current_type = self.get_type(var_name)
                if isinstance(current_type, frog_ast.OptionalType):
                    self.variable_type_map_stack[-1][var_name] = current_type.the_type

    def leave_numeric_for(self, numeric_for: frog_ast.NumericFor) -> None:
        super().leave_numeric_for(numeric_for)
        start_type = self.get_type_from_ast(numeric_for.start)
        end_type = self.get_type_from_ast(numeric_for.end)
        if not self.check_types(frog_ast.IntType(), start_type):
            self.print_error(
                numeric_for, f"Start expression has type {start_type}, expected Int"
            )
        if not self.check_types(frog_ast.IntType(), end_type):
            self.print_error(
                numeric_for, f"End expression has type {end_type}, expected Int"
            )

    def visit_generic_for(self, generic_for: frog_ast.GenericFor) -> None:
        self._refuse_value_as_type(generic_for, generic_for.var_type)
        super().visit_generic_for(generic_for)

    def leave_parameter(self, param: frog_ast.Parameter) -> None:
        self._refuse_value_as_type(param, param.type)

    def visit_variable_declaration(
        self, declaration: frog_ast.VariableDeclaration
    ) -> None:
        self._refuse_value_as_type(declaration, declaration.type)
        super().visit_variable_declaration(declaration)

    def leave_generic_for(self, generic_for: frog_ast.GenericFor) -> None:
        super().leave_generic_for(generic_for)
        over_type = self.get_type_from_ast(generic_for.over)
        element_type: PossibleType
        if isinstance(over_type, frog_ast.SetType):
            element_type = over_type.parameterization
        elif isinstance(over_type, frog_ast.ArrayType):
            element_type = over_type.element_type
        else:
            self.print_error(
                generic_for,
                f"Must iterate over Set, Array, Map.keys, Map.values, or Map.entries;"
                f" got type {over_type}",
            )
            return
        if element_type is not None and not self.check_types(
            generic_for.var_type, element_type
        ):
            self.print_error(
                generic_for,
                f"Loop variable has type {generic_for.var_type},"
                f" but iteration yields elements of type {element_type}",
            )

    def visit_reduction(self, reduction: frog_ast.Reduction) -> None:
        super().visit_reduction(reduction)

        adversary_definition = self.import_namespace[reduction.play_against.name]
        if not isinstance(adversary_definition, frog_ast.GameFile):
            self.print_error(reduction, "Adversary must be a game file")
            return

        # Build a combined namespace so that scheme FuncCalls in the adversary
        # args (e.g. UG(K, NG, H, G) in KEMCCA(UG(K, NG, H, G)).Adversary) can
        # be expanded to their field types. Scheme/primitive definitions live in
        # import_namespace but not in instantiation_namespace.
        combined_ns: frog_ast.Namespace = {
            **self.instantiation_namespace,
            **{
                name: val
                for name, val in self.import_namespace.items()
                if isinstance(val, (frog_ast.Scheme, frog_ast.Primitive))
            },
        }
        adversary_type = get_type_from_instantiable(
            reduction.play_against.name,
            proof_engine.instantiate(
                adversary_definition.games[0],
                reduction.play_against.args,
                combined_ns,
                arg_types=self._argument_types(reduction.play_against.args),
            ),
            True,
        )
        if reduction.play_against.name in self.stripped_adversaries:
            # The chain of an `at Initialize` event theorem plays the stripped
            # game, whose only oracle is Initialize (checked by E4).
            return
        reduction_type = get_type_from_instantiable(reduction.name, reduction, True)
        non_matching_method = has_matching_methods(adversary_type, reduction_type)
        if non_matching_method is not True:
            self.print_error(
                reduction,
                f"{non_matching_method} does not exist in reduction {reduction.name}",
            )

    def visit_none_expression(self, none_expression: frog_ast.NoneExpression) -> None:
        self.ast_type_map.set(none_expression, frog_ast.NoneExpression())

    def visit_method_signature(
        self, method_signature: frog_ast.MethodSignature
    ) -> None:
        parameter_names = [param.name for param in method_signature.parameters]
        if len(parameter_names) != len(set(parameter_names)):
            self.print_error(method_signature, "Duplicated parameter name")
        self._refuse_value_as_type(method_signature, method_signature.return_type)

    def visit_step(self, step: frog_ast.Step) -> None:
        if step.adversary.name not in self.import_namespace:
            self.print_error(step, f"{step.adversary.name} not found in imports")
        adversary_definition = self.import_namespace[step.adversary.name]
        if not isinstance(adversary_definition, frog_ast.GameFile):
            self.print_error(
                step, f"{step.adversary.name} must be imported as a game pair"
            )
            return
        adversary_methods = self.instantiate_and_get_type(
            adversary_definition.games[0],
            step.adversary.args,
            step.adversary.name,
            True,
        )
        challenger = step.challenger if step.reduction is None else step.reduction
        if isinstance(challenger, frog_ast.ConcreteGame):
            challenger = challenger.game
        if challenger.name not in self.import_namespace:
            self.print_error(step, f"{challenger.name} not found in imports")
        challenger_definition = self.import_namespace[challenger.name]
        if not isinstance(challenger_definition, (frog_ast.Game, frog_ast.GameFile)):
            self.print_error(step, f"{challenger.name} must be a game")
            return
        instantiated_challenger = proof_engine.instantiate(
            (
                challenger_definition
                if not isinstance(challenger_definition, frog_ast.GameFile)
                else challenger_definition.games[0]
            ),
            challenger.args,
            self.instantiation_namespace,
            arg_types=self._argument_types(challenger.args),
        )
        instantiated_methods = get_type_from_instantiable(
            challenger.name,
            instantiated_challenger,
            True,
        )

        non_matching_method = has_matching_methods(
            adversary_methods, instantiated_methods
        )
        # The stripped adversary of an `at Initialize` event only calls
        # Initialize, so the other oracles of its game need not be provided.
        if (
            non_matching_method is not True
            and step.adversary.name not in self.stripped_adversaries
        ):
            self.print_error(
                step,
                f"Method {non_matching_method} required by adversary not found in challenger",
            )

        if step.reduction is not None:
            assert isinstance(instantiated_challenger, frog_ast.Reduction)
            challenger_game_file = self.import_namespace[
                instantiated_challenger.to_use.name
            ]
            if not isinstance(challenger_game_file, frog_ast.GameFile):
                print_error(
                    step, "Instantiated challenger must correspond to a game file"
                )
                return
            challenger_from_reduction = self.instantiate_and_get_type(
                challenger_game_file.games[0],
                instantiated_challenger.to_use.args,
                instantiated_challenger.to_use.name,
                True,
            )
            if not isinstance(step.challenger, frog_ast.ConcreteGame):
                print_error(step, "Step must be a concrete game AST node")
                return

            step_game_file = self.import_namespace[step.challenger.game.name]
            if not isinstance(step_game_file, frog_ast.GameFile):
                print_error(step, "Step game must correspond to a game file")
                return

            step_challenger = self.instantiate_and_get_type(
                step_game_file.games[0],
                step.challenger.game.args,
                step.challenger.game.name,
                True,
            )
            non_matching_method = has_matching_methods(
                challenger_from_reduction, step_challenger
            )
            if non_matching_method is not True:
                self.print_error(
                    step,
                    f"Reduction composes with {instantiated_challenger.to_use} "
                    f"which has method '{non_matching_method}', "
                    f"but step's game {step.challenger.game} has no matching method. "
                    f"Check that the reduction's compose clause uses the same "
                    f"parameter types as the step",
                )

    def leave_slice(self, the_slice: frog_ast.Slice) -> None:
        sliced_expression_type = self.get_type_from_ast(the_slice.the_array)
        if not isinstance(sliced_expression_type, frog_ast.BitStringType):
            self.print_error(
                the_slice,
                f"Slice should be used on bitstring types, received {sliced_expression_type}",
            )
        start_type = self.get_type_from_ast(the_slice.start)
        end_type = self.get_type_from_ast(the_slice.end)
        if not isinstance(start_type, frog_ast.IntType):
            self.print_error(
                the_slice, f"Start slice value should be Integer, received {start_type}"
            )
        if not isinstance(end_type, frog_ast.IntType):
            self.print_error(
                the_slice, f"End slice value should be Integer, received {end_type}"
            )

        start_type_sympy = get_sympy_expression(the_slice.start)
        end_type_sympy = get_sympy_expression(the_slice.end)
        if start_type_sympy is None or end_type_sympy is None:
            self.print_error(
                the_slice,
                "Slice bounds must be integer constants or simple arithmetic expressions",
            )
            return
        # SymPy's str writes k * k as k**2, not FrogLang (F-392).
        total_length = sympy_to_expression(end_type_sympy - start_type_sympy, True)
        if total_length is None:
            total_length = frog_ast.BinaryOperation(
                frog_ast.BinaryOperators.SUBTRACT, the_slice.end, the_slice.start
            )
        self.ast_type_map.set(the_slice, frog_ast.BitStringType(total_length))

    def leave_step_assumption(self, assumption: frog_ast.StepAssumption) -> None:
        expression_type = self.get_type_from_ast(assumption.expression)
        if not self.check_types(frog_ast.BoolType(), expression_type):
            self.print_error(
                assumption, f"Expression has type {expression_type}, expected Bool"
            )

    def leave_induction(self, induction: frog_ast.Induction) -> None:
        start_type = self.get_type_from_ast(induction.start)
        end_type = self.get_type_from_ast(induction.end)
        if not self.check_types(frog_ast.IntType(), start_type):
            self.print_error(
                induction.start, f"Induction start has type {start_type}, expected Int"
            )
        if not self.check_types(frog_ast.IntType(), end_type):
            self.print_error(
                induction.start, f"Induction end has type {end_type}, expected Int"
            )

    def leave_method(self, method: frog_ast.Method) -> None:
        super().leave_method(method)
        expected_type = method.signature.return_type

        if not isinstance(expected_type, frog_ast.Void):
            has_return = visitors.SearchVisitor[frog_ast.ReturnStatement](
                lambda node: isinstance(node, frog_ast.ReturnStatement)
            ).visit(method)
            if has_return is None:
                self.print_error(
                    method,
                    f"method '{method.signature.name}' has return type"
                    f" {expected_type} but is missing a return statement",
                )

        def is_bad_return(node: frog_ast.ASTNode) -> bool:
            if not isinstance(node, frog_ast.ReturnStatement):
                return False

            expr_type = self.get_type_from_ast(node.expression)

            return not self.check_types(expected_type, expr_type)

        bad_return = visitors.SearchVisitor[frog_ast.ReturnStatement](
            is_bad_return
        ).visit(method)
        if bad_return is not None:
            got_type = self.get_type_from_ast(bad_return.expression)
            self.print_error(
                bad_return,
                f"{_truncate_expr(bad_return.expression)} has type"
                f" {self._format_type_with_alias(got_type)},"
                f" expected {expected_type}"
                f" (return type of {method.signature.name})",
            )

    def visit_variable(self, variable: frog_ast.Variable) -> None:
        my_type = self.get_type(variable.name)
        self.ast_type_map.set(variable, my_type)

    def leave_bool_type(self, bool_type: frog_ast.BoolType) -> None:
        self.ast_type_map.set(bool_type, bool_type)

    def leave_int_type(self, int_type: frog_ast.IntType) -> None:
        self.ast_type_map.set(int_type, int_type)

    def leave_optional_type(self, optional_type: frog_ast.OptionalType) -> None:
        # T? is only a type when T is: this rejects Set? and Group? the same
        # way bare Set and Group are rejected (both are kinds, not types).
        self.get_type_from_ast(optional_type.the_type)
        self.ast_type_map.set(optional_type, optional_type)

    def leave_bit_string_type(self, bit_string_type: frog_ast.BitStringType) -> None:
        if bit_string_type.parameterization is not None:
            parameterized_type = self.get_type_from_ast(
                bit_string_type.parameterization
            )
            if parameterized_type != frog_ast.IntType():
                self.print_error(
                    bit_string_type,
                    f"Bit strings must be parameterized with an integer value, got type {parameterized_type}",
                )
        self.ast_type_map.set(bit_string_type, bit_string_type)

    def leave_function_type(self, rf_type: frog_ast.FunctionType) -> None:
        self.ast_type_map.set(rf_type, rf_type)

    def leave_mod_int_type(self, mod_int_type: frog_ast.ModIntType) -> None:
        modulus_type = self.get_type_from_ast(mod_int_type.modulus)
        if modulus_type != frog_ast.IntType():
            self.print_error(
                mod_int_type,
                f"ModInt must be parameterized with an integer value, got type {modulus_type}",
            )
        self.ast_type_map.set(mod_int_type, mod_int_type)

    def leave_group_elem_type(self, group_elem_type: frog_ast.GroupElemType) -> None:
        group_type = self.get_type_from_ast(group_elem_type.group)
        if not isinstance(group_type, frog_ast.GroupType):
            self.print_error(
                group_elem_type,
                f"GroupElem must be parameterized with a Group, got type {group_type}",
            )
        self.ast_type_map.set(group_elem_type, group_elem_type)

    def leave_array_access(self, array_access: frog_ast.ArrayAccess) -> None:
        array_type = self.get_type_from_ast(array_access.the_array)
        # Map subscript: T[key] returns the value type
        if isinstance(array_type, frog_ast.MapType):
            index_type = self.get_type_from_ast(array_access.index)
            if not self.check_types(array_type.key_type, index_type):
                self.print_error(
                    array_access,
                    f"Map key type mismatch: expected"
                    f" {self._format_type_with_alias(array_type.key_type)}, got"
                    f" {self._format_type_with_alias(index_type)}",
                )
            self.ast_type_map.set(array_access, array_type.value_type)
            return
        # Tuple indexing: tuple[integer_constant]
        if not isinstance(array_access.index, frog_ast.Integer):
            self.print_error(array_access, "Index must be an integer constant")
            return
        if not isinstance(array_type, frog_ast.ProductType):
            self.print_error(
                array_access, f"Must access a tuple type, received {array_type}"
            )
            return
        index = array_access.index.num
        if index >= len(array_type.types):
            self.print_error(array_access, "Index out of bounds")
        self.ast_type_map.set(array_access, array_type.types[index])

    def leave_array_type(self, array_type: frog_ast.ArrayType) -> None:
        count_type = self.get_type_from_ast(array_type.count)
        if not self.check_types(frog_ast.IntType(), count_type):
            self.print_error(
                array_type, f"Array count has type {count_type}, expected Int"
            )
        self.ast_type_map.set(array_type, array_type)

    def leave_map_type(self, map_type: frog_ast.MapType) -> None:
        self.ast_type_map.set(map_type, map_type)

    def leave_unary_operation(self, unary_op: frog_ast.UnaryOperation) -> None:
        if unary_op.operator == frog_ast.UnaryOperators.NOT:
            expression_type = self.get_type_from_ast(unary_op.expression)
            if not self.check_types(frog_ast.BoolType(), expression_type):
                self.print_error(
                    unary_op,
                    f"{unary_op.expression} has type {expression_type}, expected Bool",
                )
            self.ast_type_map.set(unary_op, frog_ast.BoolType())
        elif unary_op.operator == frog_ast.UnaryOperators.MINUS:
            expression_type = self.get_type_from_ast(unary_op.expression)
            if isinstance(expression_type, frog_ast.ModIntType):
                self.ast_type_map.set(unary_op, expression_type)
            elif self.check_types(frog_ast.IntType(), expression_type):
                self.ast_type_map.set(unary_op, frog_ast.IntType())
            else:
                self.print_error(
                    unary_op,
                    f"{unary_op.expression} has type {expression_type}, expected Int or ModInt",
                )
        elif unary_op.operator == frog_ast.UnaryOperators.SIZE:
            expression_type = self.get_type_from_ast(unary_op.expression)
            if not isinstance(expression_type, frog_ast.SetType):
                self.print_error(
                    unary_op, f"Can only get size of sets, has type {expression_type}"
                )
            self.ast_type_map.set(unary_op, frog_ast.IntType())

    def leave_product_type(self, product_type: frog_ast.ProductType) -> None:
        self.ast_type_map.set(product_type, product_type)

    def leave_binary_operation(self, bin_op: frog_ast.BinaryOperation) -> None:
        left_type = self.get_type_from_ast(bin_op.left_expression)
        right_type = self.get_type_from_ast(bin_op.right_expression)

        if bin_op.operator == frog_ast.BinaryOperators.ADD:
            if isinstance(left_type, frog_ast.ModIntType) and isinstance(
                right_type, frog_ast.ModIntType
            ):
                if not self.check_types(left_type, right_type):
                    self.print_error(
                        bin_op,
                        f"ModInt addition requires matching moduli, got {left_type} and {right_type}",
                    )
                self.ast_type_map.set(bin_op, left_type)
            elif isinstance(left_type, frog_ast.IntType) and isinstance(
                right_type, frog_ast.IntType
            ):
                self.ast_type_map.set(bin_op, frog_ast.IntType())
            elif isinstance(left_type, frog_ast.BitStringType) and isinstance(
                right_type, frog_ast.BitStringType
            ):
                if not self.check_types(left_type, right_type):
                    self.print_error(
                        bin_op,
                        f"Left expression and right expression have different types: {left_type} and {right_type}",
                    )
                self.ast_type_map.set(bin_op, left_type)
            else:
                self.print_error(
                    bin_op,
                    f"Cannot add types {left_type} and {right_type}",
                )
        elif bin_op.operator == frog_ast.BinaryOperators.SUBTRACT:
            if isinstance(left_type, frog_ast.ModIntType) and isinstance(
                right_type, frog_ast.ModIntType
            ):
                if not self.check_types(left_type, right_type):
                    self.print_error(
                        bin_op,
                        f"ModInt subtraction requires matching moduli, got {left_type} and {right_type}",
                    )
                self.ast_type_map.set(bin_op, left_type)
            elif left_type == frog_ast.IntType() and right_type == frog_ast.IntType():
                self.ast_type_map.set(bin_op, frog_ast.IntType())
            else:
                self.print_error(
                    bin_op,
                    f"Can not use operator - with types {left_type} and {right_type}",
                )
        elif bin_op.operator == frog_ast.BinaryOperators.MULTIPLY:
            if isinstance(left_type, frog_ast.ModIntType) and isinstance(
                right_type, frog_ast.ModIntType
            ):
                if not self.check_types(left_type, right_type):
                    self.print_error(
                        bin_op,
                        f"ModInt multiplication requires matching moduli, got {left_type} and {right_type}",
                    )
                self.ast_type_map.set(bin_op, left_type)
            elif left_type == frog_ast.IntType() and right_type == frog_ast.IntType():
                self.ast_type_map.set(bin_op, frog_ast.IntType())
            elif isinstance(left_type, frog_ast.GroupElemType) and isinstance(
                right_type, frog_ast.GroupElemType
            ):
                if not self.check_types(left_type, right_type):
                    self.print_error(
                        bin_op,
                        f"GroupElem multiplication requires matching groups, got {left_type} and {right_type}",
                    )
                self.ast_type_map.set(bin_op, left_type)
            else:
                self.print_error(
                    bin_op,
                    f"Can not use operator * with types {left_type} and {right_type}",
                )
        elif bin_op.operator == frog_ast.BinaryOperators.DIVIDE:
            if isinstance(left_type, frog_ast.ModIntType) and isinstance(
                right_type, frog_ast.ModIntType
            ):
                if not self.check_types(left_type, right_type):
                    self.print_error(
                        bin_op,
                        f"ModInt division requires matching moduli, got {left_type} and {right_type}",
                    )
                self.ast_type_map.set(bin_op, left_type)
            elif left_type == frog_ast.IntType() and right_type == frog_ast.IntType():
                # Division on Int has no meaning in FrogLang: '/' is
                # multiplication by the inverse on ModInt<q> and GroupElem<G>.
                self.print_error(
                    bin_op,
                    "Cannot use operator / on Int: division is defined only on"
                    " ModInt<q> (multiplication by the inverse) and GroupElem<G>",
                    hint="compute in a ModInt<q> type instead",
                )
            elif isinstance(left_type, frog_ast.GroupElemType) and isinstance(
                right_type, frog_ast.GroupElemType
            ):
                if not self.check_types(left_type, right_type):
                    self.print_error(
                        bin_op,
                        f"GroupElem division requires matching groups, got {left_type} and {right_type}",
                    )
                self.ast_type_map.set(bin_op, left_type)
            else:
                self.print_error(
                    bin_op,
                    f"Can not use operator / with types {left_type} and {right_type}",
                )
        elif bin_op.operator == frog_ast.BinaryOperators.EXPONENTIATE:
            if isinstance(left_type, frog_ast.ModIntType) and isinstance(
                right_type, frog_ast.IntType
            ):
                self.ast_type_map.set(bin_op, left_type)
            elif isinstance(left_type, frog_ast.GroupElemType) and isinstance(
                right_type, (frog_ast.ModIntType, frog_ast.IntType)
            ):
                # A group exponent is read modulo the group's order, so a
                # ModInt exponent must live in ModInt<G.order>; an exponent of
                # another modulus has no meaning as a scalar of G.
                group_order = frog_ast.ModIntType(
                    frog_ast.FieldAccess(left_type.group, "order")
                )
                if isinstance(right_type, frog_ast.ModIntType) and not (
                    self.check_types(group_order, right_type)
                ):
                    self.print_error(
                        bin_op,
                        f"Exponent of a {left_type} must have type Int or"
                        f" {group_order}, got {right_type}",
                        hint=f"declare the exponent as {group_order}",
                    )
                self.ast_type_map.set(bin_op, left_type)
            else:
                self.print_error(
                    bin_op,
                    f"Exponentiation requires ModInt or GroupElem base, got {left_type} ^ {right_type}",
                )
        elif bin_op.operator == frog_ast.BinaryOperators.AND:
            if left_type == frog_ast.BoolType() and right_type == frog_ast.BoolType():
                self.ast_type_map.set(bin_op, frog_ast.BoolType())
            else:
                self.print_error(
                    bin_op,
                    f"&& operator not supported for {left_type} and {right_type}",
                )
        elif bin_op.operator == frog_ast.BinaryOperators.OR:
            if left_type == frog_ast.BoolType() and right_type == frog_ast.BoolType():
                self.ast_type_map.set(bin_op, frog_ast.BoolType())
            elif isinstance(left_type, frog_ast.BitStringType) and isinstance(
                right_type, frog_ast.BitStringType
            ):
                if left_type.parameterization and right_type.parameterization:
                    first_length = get_sympy_expression(left_type.parameterization)
                    second_length = get_sympy_expression(right_type.parameterization)
                    if first_length is None or second_length is None:
                        print_error(
                            bin_op,
                            "Could not convert first length or second length to sympy expression",
                        )
                        return
                    # SymPy's str writes k * k as k**2, not FrogLang (F-392).
                    total_length = sympy_to_expression(
                        first_length + second_length, True
                    )
                    self.ast_type_map.set(
                        bin_op,
                        frog_ast.BitStringType(
                            total_length
                            if total_length is not None
                            else frog_ast.BinaryOperation(
                                frog_ast.BinaryOperators.ADD,
                                left_type.parameterization,
                                right_type.parameterization,
                            )
                        ),
                    )
                else:
                    self.ast_type_map.set(bin_op, frog_ast.BitStringType(None))
            else:
                self.print_error(
                    bin_op,
                    f"|| operator not supported for {left_type} and {right_type}",
                )
        elif bin_op.operator in (
            frog_ast.BinaryOperators.EQUALS,
            frog_ast.BinaryOperators.NOTEQUALS,
        ):
            if not _types_comparable(left_type, right_type):
                self.print_error(
                    bin_op,
                    f"Cannot compare different types {left_type} and {right_type}",
                )
            self.ast_type_map.set(bin_op, frog_ast.BoolType())
        elif bin_op.operator in (
            frog_ast.BinaryOperators.LT,
            frog_ast.BinaryOperators.GT,
            frog_ast.BinaryOperators.LEQ,
            frog_ast.BinaryOperators.GEQ,
        ):
            if left_type != frog_ast.IntType() or right_type != frog_ast.IntType():
                self.print_error(
                    bin_op,
                    f"Can only compare Int types, types are {left_type}, {right_type}",
                )
            self.ast_type_map.set(bin_op, frog_ast.BoolType())
        elif bin_op.operator in (
            frog_ast.BinaryOperators.UNION,
            frog_ast.BinaryOperators.SUBSETS,
            frog_ast.BinaryOperators.SETMINUS,
        ):

            def is_parameterized_set(the_type: PossibleType) -> bool:
                return (
                    isinstance(the_type, frog_ast.SetType)
                    and the_type.parameterization is not None
                    or isinstance(the_type, frog_ast.Variable)
                )

            if not is_parameterized_set(left_type) and not is_parameterized_set(
                right_type
            ):
                self.print_error(
                    bin_op,
                    "At least one of the types should be a parameterized set,"
                    f"instead received {left_type} and {right_type}",
                )

            left_types: list[PossibleType] = []
            right_types: list[PossibleType] = []

            def add_possible_types(
                the_type: PossibleType, the_array: list[PossibleType]
            ) -> None:
                the_array.append(the_type)
                if isinstance(the_type, frog_ast.SetType) and the_type.parameterization:
                    the_array.append(the_type.parameterization)

            add_possible_types(left_type, left_types)
            add_possible_types(right_type, right_types)

            # For subsets, both sides just need to be set-like types;
            # the constraint is validated at instantiation time.
            # For union/setminus, the types must be compatible.
            if bin_op.operator != frog_ast.BinaryOperators.SUBSETS:
                satisfied = False
                for l_type in left_types:
                    for r_type in right_types:
                        satisfied = satisfied or self.check_types(l_type, r_type)

                if not satisfied:
                    self.print_error(
                        bin_op,
                        f"Cannot perform set operation {bin_op.operator.value} {left_type} and {right_type}",
                    )
            self.ast_type_map.set(
                bin_op,
                (
                    frog_ast.BoolType()
                    if bin_op.operator == frog_ast.BinaryOperators.SUBSETS
                    else left_type
                ),
            )
        elif bin_op.operator == frog_ast.BinaryOperators.IN:
            if isinstance(right_type, frog_ast.MapType):
                if not self.check_types(right_type.key_type, left_type):
                    self.print_error(
                        bin_op,
                        f"Cannot see if {self._format_type_with_alias(left_type)} is in"
                        f" {self._format_type_with_alias(right_type)}",
                    )
            elif isinstance(right_type, frog_ast.SetType):
                if not right_type.parameterization:
                    self.print_error(
                        bin_op,
                        f"Set type for {bin_op.right_expression} must be parameterized",
                    )
                    return
                if not self.check_types(right_type.parameterization, left_type):
                    self.print_error(
                        bin_op,
                        f"Cannot see if {self._format_type_with_alias(left_type)} is in"
                        f" {self._format_type_with_alias(right_type)}",
                    )
            else:
                self.print_error(
                    bin_op,
                    f"{bin_op.right_expression} has type"
                    f" {self._format_type_with_alias(right_type)}, expected Set or Map",
                )
                return
            self.ast_type_map.set(bin_op, frog_ast.BoolType())

    def leave_integer(self, num: frog_ast.Integer) -> None:
        self.ast_type_map.set(num, frog_ast.IntType())

    def leave_boolean(self, bool_const: frog_ast.Boolean) -> None:
        self.ast_type_map.set(bool_const, frog_ast.BoolType())

    def leave_tuple(self, the_tuple: frog_ast.Tuple) -> None:
        types: list[frog_ast.Type] = []
        for expression in the_tuple.values:
            expression_type = self.get_type_from_ast(expression)
            if not isinstance(expression_type, frog_ast.Type):
                print_error(
                    the_tuple,
                    f"{expression} should evaluate to a simple type, received {expression_type}",
                )
                return
            types.append(expression_type)
        self.ast_type_map.set(the_tuple, frog_ast.ProductType(types))

    def leave_set(self, the_set: frog_ast.Set) -> None:
        if not the_set.elements:
            self.print_error(
                the_set,
                "Empty set literal {} is not supported;"
                " set state variables are implicitly initialized to empty",
            )
            return
        element_types: list[frog_ast.Type] = []
        for element in the_set.elements:
            element_type = self.get_type_from_ast(element)
            if not isinstance(element_type, frog_ast.Type):
                self.print_error(
                    the_set,
                    f"{element} should evaluate to a simple type,"
                    f" received {element_type}",
                )
                return
            element_types.append(element_type)
        first_type = element_types[0]
        for i, etype in enumerate(element_types[1:], start=1):
            if not self.check_types(first_type, etype):
                self.print_error(
                    the_set,
                    f"Set element {the_set.elements[i]} has type {etype},"
                    f" expected {first_type}",
                )
                return
        self.ast_type_map.set(the_set, frog_ast.SetType(first_type))

    def leave_field(self, field: frog_ast.Field) -> None:
        super().leave_field(field)
        if (
            field.type == frog_ast.SetType()
            and isinstance(field.value, frog_ast.Type)
            and isinstance(
                self._resolve_type_alias(field.value), frog_ast.NoneExpression
            )
        ):
            # F-421: `None` is a value, not a type. The AST class of the
            # literal also counts as a Type, so `Set K = None;` passed the
            # Type check below, and values of K were then read as never None.
            self.print_error(
                field,
                f"The set {field.name} is defined as None, which is a value,"
                " not a type",
            )
            return
        if field.type == frog_ast.SetType():
            # F-423: an alias names a type; with `BitString<8>? c`, `Set K =
            # c;` made K stand for the type of c, while the engine reads K
            # as an abstract set, whose values are never None.
            found = self._value_in_type(field.value)
            if found is not None:
                self.print_error(
                    field,
                    f"The set {field.name} is defined as {field.value}:"
                    f" {found[0]} is a value of type {found[1]}, not a type",
                )
                return
        elif self._refuse_value_as_type(field, field.type):
            return
        if field.value:
            the_type = self.get_type_from_ast(field.value)
            if not self.check_types(field.type, the_type):
                self.print_error(
                    field,
                    f"Field initializer has type {the_type}, expected {field.type}",
                )

    def leave_field_access(self, field_acess: frog_ast.FieldAccess) -> None:
        object_type = self.get_type_from_ast(field_acess.the_object)
        if isinstance(object_type, frog_ast.FunctionType):
            if field_acess.name == "domain":
                self.ast_type_map.set(
                    field_acess, frog_ast.SetType(object_type.domain_type)
                )
            else:
                self.print_error(
                    field_acess,
                    f"Function has no field '{field_acess.name}'"
                    " (only 'domain' is available)",
                )
            return
        if isinstance(object_type, frog_ast.GroupType):
            if field_acess.name in ("generator", "identity"):
                self.ast_type_map.set(
                    field_acess,
                    frog_ast.GroupElemType(field_acess.the_object),
                )
            elif field_acess.name == "order":
                self.ast_type_map.set(field_acess, frog_ast.IntType())
            else:
                self.print_error(
                    field_acess,
                    f"Group has no field '{field_acess.name}'"
                    " (only 'generator', 'order', and 'identity' are available)",
                )
            return
        if isinstance(object_type, frog_ast.MapType):
            if field_acess.name == "keys":
                self.ast_type_map.set(
                    field_acess, frog_ast.SetType(object_type.key_type)
                )
            elif field_acess.name == "values":
                self.ast_type_map.set(
                    field_acess, frog_ast.SetType(object_type.value_type)
                )
            elif field_acess.name == "entries":
                self.ast_type_map.set(
                    field_acess,
                    frog_ast.SetType(
                        frog_ast.ProductType(
                            [object_type.key_type, object_type.value_type]
                        )
                    ),
                )
            else:
                self.print_error(
                    field_acess,
                    f"Map has no field '{field_acess.name}'"
                    " (only 'keys', 'values', and 'entries' are available)",
                )
            return
        if not isinstance(object_type, visitors.InstantiableType):
            self.print_error(
                field_acess,
                f"Cannot access field '{field_acess.name}' on type {self._format_type_with_alias(object_type)}",
            )
            return
        member = object_type.members[field_acess.name]  # type: ignore[index]
        # Qualify method signature Int variable references with the object name
        # so that e.g. Variable("lambda") becomes FieldAccess(Variable("G"), "lambda")
        # to distinguish the primitive's internal names from the scheme's local names.
        if isinstance(member, frog_ast.MethodSignature) and isinstance(
            field_acess.the_object, frog_ast.Variable
        ):
            int_fields = {
                k
                for k, v in object_type.members.items()
                if not isinstance(v, frog_ast.MethodSignature)
                and isinstance(v, frog_ast.IntType)
            }
            if int_fields:
                qualify_aliases: dict[str, frog_ast.ASTNode] = {
                    fname: frog_ast.FieldAccess(
                        frog_ast.Variable(field_acess.the_object.name), fname
                    )
                    for fname in int_fields
                }
                member = _substitute_field_aliases(member, qualify_aliases)
        self.ast_type_map.set(field_acess, member)  # type: ignore[arg-type]

    def leave_binary_num(self, binary_num: frog_ast.BinaryNum) -> None:
        self.ast_type_map.set(
            binary_num, frog_ast.BitStringType(frog_ast.Integer(binary_num.length))
        )

    def leave_bit_string_literal(
        self, bit_string_literal: frog_ast.BitStringLiteral
    ) -> None:
        self.ast_type_map.set(
            bit_string_literal, frog_ast.BitStringType(bit_string_literal.length)
        )

    def leave_assignment(self, assignment: frog_ast.Assignment) -> None:
        super().leave_assignment(assignment)
        if assignment.the_type is not None and self._refuse_value_as_type(
            assignment, assignment.the_type
        ):
            return
        expected_type = (
            assignment.the_type
            if assignment.the_type is not None
            else self.get_type_from_ast(assignment.var)
        )
        found_type = self.get_type_from_ast(assignment.value)
        if not self.check_types(expected_type, found_type):
            self.print_error(
                assignment,
                f"{_truncate_expr(assignment.value)} has type {found_type}, expected {expected_type}",
            )

    def _check_samplable(
        self, location: frog_ast.ASTNode, sampled_from: PossibleType
    ) -> None:
        """Reject sampling domains that carry no uniform distribution.

        Bool, BitString<n>, ModInt<q> and friends are finite, so a uniform
        draw is well defined. Int is unbounded, and an optional type has no
        natural weight for None, so neither admits one. Applies to both
        sampling forms ('<-' and '<-uniq[S]' / '<- T \\ E'), and to every
        component of a product or array type, written directly or reached
        through an alias: a draw of '[BitString<n>?, BitString<n>]' draws its
        first component from an optional type. A drawn 'Function<D, R>' draws
        each output from R, so R is held to the same rule (ruling Q10(b)).

        A whole map is never drawn (ruling Q16): which keys a drawn
        'Map<K, V>' would hold is undefined, and 'Function<K, V>' gives a
        random table. So a Map anywhere a draw draws from (the sampled type,
        a component of a product or array, a Function's range) is refused;
        the element draw 'M[k] <- V;' samples from V and is unaffected.
        """
        resolved = self._resolve_type_alias(sampled_from)
        drawn_map = self._drawn_part(
            resolved, frozenset(), lambda part: isinstance(part, frog_ast.MapType)
        )
        if isinstance(drawn_map, frog_ast.MapType):
            inner = "" if drawn_map is resolved else f" (it draws the map {drawn_map})"
            key, value = drawn_map.key_type, drawn_map.value_type
            if self._unsamplable_component(value, frozenset()) is None:
                table, entry = f"Function<{key}, {value}>", str(value)
            else:
                table, entry = f"Function<{key}, R> with a finite range R", "R"
            self.print_error(
                location,
                f"Cannot sample from {resolved}: a whole map cannot be"
                f" drawn{inner}",
                hint=f"draw a {table} for a random table, or draw single"
                f" entries with M[k] <- {entry};",
            )
        component = self._unsamplable_component(resolved, frozenset())
        if component is not None and isinstance(resolved, frog_ast.FunctionType):
            inner = (
                ""
                if component == self._resolve_type_alias(resolved.range_type)
                else f" has the component {component}, which"
            )
            self.print_error(
                location,
                f"Cannot sample from {resolved}: its range"
                f" {resolved.range_type}{inner} has no uniform distribution"
                " (uniform sampling requires a finite type)",
                hint="use a finite range such as BitString<n> or ModInt<q>",
            )
        if component is not None and component is not resolved:
            self.print_error(
                location,
                f"Cannot sample from {resolved}: its component {component}"
                " has no uniform distribution (uniform sampling requires a"
                " finite type)",
                hint="sample each component from a finite type",
            )
        if isinstance(resolved, frog_ast.IntType):
            self.print_error(
                location,
                "Cannot sample from Int: uniform sampling requires a finite type",
                hint="use a bounded type such as BitString<n> or ModInt<q>",
            )
        if isinstance(resolved, frog_ast.OptionalType):
            self.print_error(
                location,
                f"Cannot sample from optional type {resolved}:"
                " uniform sampling requires a finite type",
                hint=f"sample from {resolved.the_type} instead",
            )

    def check_sampled_let(self, let: frog_ast.Field) -> None:
        """A sampled proof 'let:' entry ('Function<D, R> H <- Function<D, R>;')
        is a draw of its type, held to the same rule as a '<-' statement."""
        self._check_samplable(let, let.type)

    def _unsamplable_component(
        self, the_type: PossibleType | frog_ast.Expression, seen: frozenset[str]
    ) -> Optional[frog_ast.Type]:
        """The first part of a sampled type that has no uniform distribution
        (Int or optional), as `_drawn_part` finds it; None if there is
        none."""
        found = self._drawn_part(
            the_type,
            seen,
            lambda part: isinstance(part, (frog_ast.IntType, frog_ast.OptionalType)),
        )
        return found if isinstance(found, frog_ast.Type) else None

    def _drawn_part(
        self,
        the_type: PossibleType | frog_ast.Expression,
        seen: frozenset[str],
        matches: Callable[[PossibleType | frog_ast.Expression], bool],
    ) -> PossibleType | frog_ast.Expression | None:
        """The first part of a sampled type that a draw draws from and that
        `matches` accepts: the type itself, else a component of a product or
        array type or the range of a Function type, at any depth, each part
        resolved through its aliases (a 'Set P = [A, [Int, B]];' alias holds a
        tuple of types); None if there is none. A Function's domain is not
        drawn from, so it may be anything. A Map is not descended into: a
        whole map is never drawn (ruling Q16), which `_check_samplable`
        checks first."""
        if isinstance(the_type, frog_ast.Variable):
            if the_type.name in seen:
                return None
            seen = seen | {the_type.name}
            alias = self.instantiation_namespace.get(the_type.name)
            if isinstance(alias, frog_ast.Tuple):
                the_type = alias
            else:
                resolved = self._resolve_type_alias(the_type)
                if resolved is the_type or not isinstance(resolved, frog_ast.Type):
                    return None
                the_type = resolved
        if matches(the_type):
            return the_type
        parts: list[PossibleType | frog_ast.Expression] = []
        if isinstance(the_type, frog_ast.ProductType):
            parts = list(the_type.types)
        elif isinstance(the_type, frog_ast.Tuple):
            parts = list(the_type.values)
        elif isinstance(the_type, frog_ast.ArrayType):
            parts = [the_type.element_type]
        elif isinstance(the_type, frog_ast.FunctionType):
            parts = [the_type.range_type]
        for part in parts:
            found = self._drawn_part(part, seen, matches)
            if found is not None:
                return found
        return None

    def _check_domain_is_a_type(
        self, location: frog_ast.ASTNode, domain: PossibleType | frog_ast.Expression
    ) -> None:
        """Refuse a draw from a name declared with a set or map type
        (ruling Q20).

        `frog_ast.Variable` (and `FieldAccess`) stands for both a value and a
        type name, so for a field `Set<BitString<n>> S` the draw
        `Set<BitString<n>> U <- S;` would check as a draw from the type of
        `S`: a draw of a whole set, which nothing defines. A draw's domain must
        be a type, so a domain naming a value whose declared type is
        `Set<T>` or `Map<K, V>` is refused: a field, local or parameter of any
        kind, a proof `let:` entry, a member `E.S` of an instance whose field
        is declared so, and the `keys`, `values`, `entries` or `domain` of a
        map or function. A name declared with the bare kind `Set` (a `Set K`
        parameter, a `Set Key = ...;` alias, `E.Key`, a `let:` `Set K;`) is a
        type and is unaffected. A map is refused first as a whole-map draw
        (`_check_samplable`), whose message it keeps."""
        declared: PossibleType = None
        if isinstance(domain, frog_ast.Variable):
            declared = self._recorded_type(domain)
        elif isinstance(domain, frog_ast.FieldAccess):
            owner = self._recorded_type(domain.the_object)
            if isinstance(owner, frog_ast.Type):
                owner = self._resolve_type_alias(owner)
            if (
                isinstance(owner, visitors.InstantiableType)
                and domain.name in owner.set_aliases
            ):
                return
            declared = self._recorded_type(domain)
        element: Optional[frog_ast.Type] = None
        if (
            isinstance(declared, frog_ast.SetType)
            and declared.parameterization is not None
        ):
            element = declared.parameterization
        elif not isinstance(declared, frog_ast.MapType):
            return
        hint = ""
        # Suggest the element type only where a draw from it is accepted.
        not_drawable = (
            frog_ast.IntType,
            frog_ast.OptionalType,
            frog_ast.MapType,
            frog_ast.SetType,
        )
        if element is not None and (
            self._drawn_part(
                element, frozenset(), lambda part: isinstance(part, not_drawable)
            )
            is None
        ):
            hint = (
                f"draw from a type such as {element}; to leave out the members"
                f" of {domain}, draw from {element} \\ {domain}"
            )
        self.print_error(
            location,
            f"Cannot sample from {domain}: {domain} is a value of type"
            f" {declared}, not a type (a draw's domain must be a type)",
            hint=hint,
        )

    def _recorded_type(self, node: frog_ast.ASTNode) -> PossibleType:
        """The type recorded for `node` when it was visited (None if none):
        for a name, the type it was declared with, not resolved through
        aliases."""
        try:
            return self.ast_type_map.get(node)
        except KeyError:
            return None

    def leave_sample(self, sample: frog_ast.Sample) -> None:
        super().leave_sample(sample)
        if not isinstance(sample.sampled_from, frog_ast.Type):
            self.print_error(
                sample,
                "Right-hand side of '<-' must be a type (for random sampling);"
                " use '=' for assignment from expressions",
            )
            return
        expected_type = (
            sample.the_type
            if sample.the_type is not None
            else self.get_type_from_ast(sample.var)
        )
        found_type = self.get_type_from_ast(sample.sampled_from)
        self._check_samplable(sample, found_type)
        self._check_domain_is_a_type(sample, sample.sampled_from)
        if (
            sample.the_type is not None
            and self._refuse_value_as_type(sample, sample.the_type)
        ) or self._refuse_value_as_type(sample, sample.sampled_from):
            return
        if not self.check_types(expected_type, found_type):
            self.print_error(
                sample,
                f"{_truncate_expr(sample.sampled_from)} has type {found_type}, expected {expected_type}",
            )

    def leave_unique_sample(self, unique_sample: frog_ast.UniqueSample) -> None:
        super().leave_unique_sample(unique_sample)
        self._check_samplable(unique_sample, unique_sample.sampled_from)
        self._check_domain_is_a_type(unique_sample, unique_sample.sampled_from)
        if (
            unique_sample.the_type is not None
            and self._refuse_value_as_type(unique_sample, unique_sample.the_type)
        ) or self._refuse_value_as_type(unique_sample, unique_sample.sampled_from):
            return
        # Check that unique_set has type Set<D> and sampled_from has type D
        set_type = self.get_type_from_ast(unique_sample.unique_set)
        if not isinstance(set_type, frog_ast.SetType):
            self.print_error(
                unique_sample,
                f"Unique sample set must be a Set type, got {set_type}",
            )
            return
        if set_type.parameterization is None:
            self.print_error(
                unique_sample,
                "Unique sample set must be a parameterized Set<D>",
            )
            return
        # The two surface forms are distinct constructs (see
        # frog_ast.UniqueSample). `x <-uniq[S] T` is stateful freshness: it
        # implicitly inserts the draw into S, so S must be a mutable Set
        # lvalue (a Set variable/field) or a sampled Function's `.domain`
        # (the hidden per-RF set). Literal/computed/view exclusion sets have
        # nowhere to insert and belong to the pure one-shot form
        # `x <- T \ E`, which carries no insertion.
        if unique_sample.surface_form == "uniq":
            exclusion = unique_sample.unique_set
            is_rf_domain = (
                isinstance(exclusion, frog_ast.FieldAccess)
                and exclusion.name == "domain"
            )
            is_map_view = isinstance(
                exclusion, frog_ast.FieldAccess
            ) and exclusion.name in ("keys", "values", "entries")
            is_lvalue = isinstance(exclusion, (frog_ast.Variable, frog_ast.FieldAccess))
            if not is_rf_domain and (is_map_view or not is_lvalue):
                self.print_error(
                    unique_sample,
                    "The `x <-uniq[S] T` form requires S to be a mutable Set "
                    "variable/field or a sampled Function's `.domain`; got "
                    f"`{exclusion}`. Use the one-shot exclusion form "
                    "`x <- T \\ E;` for literal, computed, or view exclusion "
                    "sets (it performs no insertion).",
                )
                return
        # Exclusion-set elements must be values in the sampled-from type,
        # so the sampled type plays the 'declared' role (mirrors
        # `ModInt<q> x = 0;` where ModInt accepts an Int literal).
        if not self.check_types(unique_sample.sampled_from, set_type.parameterization):
            self.print_error(
                unique_sample,
                f"Set element type {set_type.parameterization} does not match"
                f" sampled type {unique_sample.sampled_from}",
            )
        expected_type = (
            unique_sample.the_type
            if unique_sample.the_type is not None
            else self.get_type_from_ast(unique_sample.var)
        )
        if not self.check_types(expected_type, unique_sample.sampled_from):
            self.print_error(
                unique_sample,
                f"Declared type {expected_type} does not match"
                f" sampled type {unique_sample.sampled_from}",
            )

    def leave_parameterized_game(
        self, parameterized_game: frog_ast.ParameterizedGame
    ) -> None:
        definition = self.import_namespace[parameterized_game.name]

        if isinstance(definition, frog_ast.GameFile):
            # Type-check instantiation of both games in the pair
            for game in definition.games:
                self._check_instantiation(
                    parameterized_game,
                    game,
                    parameterized_game.args,
                    self._get_file_name_from_instantiable(parameterized_game.name),
                )
            # Set type from first game for field access (e.g., G(E).count)
            self.ast_type_map.set(
                parameterized_game,
                self.instantiate_and_get_type(
                    definition.games[0],
                    parameterized_game.args,
                    parameterized_game.name,
                ),
            )
        elif isinstance(definition, frog_ast.Game):
            # Pass the full variable_type_map_stack so induction variables
            # (substituted into the body) are in scope for the inner checker.
            self._check_instantiation(
                parameterized_game,
                definition,
                parameterized_game.args,
                self._get_file_name_from_instantiable(parameterized_game.name),
                [dict(d) for d in self.variable_type_map_stack],
            )
            self.ast_type_map.set(
                parameterized_game,
                self.instantiate_and_get_type(
                    definition,
                    parameterized_game.args,
                    parameterized_game.name,
                ),
            )
        else:
            print_error(parameterized_game, f"{parameterized_game} is not a Game")

    def leave_concrete_game(self, concrete_game: frog_ast.ConcreteGame) -> None:
        definition = self.import_namespace.get(concrete_game.game.name)
        if not isinstance(definition, frog_ast.GameFile):
            return
        # Find the game matching the concrete name (e.g., "Left", "Real")
        target_game = None
        for game in definition.games:
            if game.name == concrete_game.which:
                target_game = game
                break
        if target_game is None:
            return
        instantiated = proof_engine.instantiate(
            target_game,
            concrete_game.game.args,
            self.instantiation_namespace,
            arg_types=self._argument_types(concrete_game.game.args),
        )
        self.ast_type_map.set(
            concrete_game,
            get_type_from_instantiable(concrete_game.which, instantiated),
        )

    def _check_instantiation(
        self,
        location: frog_ast.ASTNode,
        scheme: frog_ast.Instantiable,
        args: list[frog_ast.Expression],
        file_name: str,
        variable_type_map_stack: VariableTypeMapStackType = None,
    ) -> frog_ast.Instantiable:
        expected_args_count = len(scheme.parameters)
        passed_args_count = len(args)
        if expected_args_count != passed_args_count:
            self.print_error(
                location,
                f"Expected {expected_args_count} arguments, received {passed_args_count}",
            )
        param_names = [param.name for param in scheme.parameters]
        if len(param_names) != len(set(param_names)):
            self.print_error(scheme, "Duplicated parameter name")

        arg_types = [self.get_type_from_ast(arg) for arg in args]

        # Build parameter bindings sequentially so that later parameters
        # (e.g., Function<D, R>) can be resolved using earlier ones
        # (e.g., Set D = GroupElem<G>).
        param_bindings: dict[str, frog_ast.Expression] = {}
        for index, param in enumerate(scheme.parameters):
            # Resolve the expected type using bindings accumulated so far
            expected_type = param.type
            if param_bindings:
                old_ns = self.instantiation_namespace
                self.instantiation_namespace = {**old_ns, **param_bindings}
                resolved = self._resolve_type_alias(expected_type)
                self.instantiation_namespace = old_ns
                if isinstance(resolved, frog_ast.Type):
                    expected_type = resolved
            if not self.check_types(expected_type, arg_types[index]):
                self.print_error(
                    location,
                    f"Argument {args[index]} has type {arg_types[index]},"
                    f" expected {expected_type}"
                    f" (parameter '{param.name}' of {scheme.name})",
                )
            # Record binding for subsequent parameters
            arg_t = arg_types[index]
            if isinstance(arg_t, frog_ast.Type):
                param_bindings[param.name] = arg_t  # type: ignore[assignment]
            self._check_set_argument_not_optional(
                location, scheme, param, args[index], arg_t
            )

        # The argument types decide whether a parameter stores its argument
        # with a change of value (an Int into a ModInt, F-374), which
        # instantiation binds as a game field or refuses for a scheme.
        known_arg_types: list[Optional[frog_ast.Type]] = [
            arg_type if isinstance(arg_type, frog_ast.Type) else None
            for arg_type in arg_types
        ]

        # Check cache to avoid redundant instantiation and type-checking
        cache_key = (
            scheme.name,
            tuple(str(a) for a in args),
            tuple(str(t) for t in known_arg_types),
        )
        cached = self._instantiation_cache.get(cache_key)
        if cached is not None:
            # Re-propagate subsets constraints from the cached result
            subsets_pairs = _extract_subsets_pairs(cached)
            for pair in subsets_pairs:
                if pair not in self.subsets_pairs:
                    self.subsets_pairs.append(pair)
            return cached

        # Build a combined namespace so that scheme/primitive FuncCall args
        # (e.g. UG(K, NG, H, G)) can be expanded to their field types during
        # instantiation. Scheme/primitive definitions live in import_namespace
        # but not in instantiation_namespace.
        combined_ns: frog_ast.Namespace = {
            **self.instantiation_namespace,
            **{
                name: val
                for name, val in self.import_namespace.items()
                if isinstance(val, (frog_ast.Scheme, frog_ast.Primitive))
            },
        }

        instantiated_scheme = proof_engine.instantiate(
            scheme, args, combined_ns, arg_types=known_arg_types
        )

        # Extract subsets constraints from requires clauses
        subsets_pairs = _extract_subsets_pairs(instantiated_scheme)
        # Propagate to parent visitor so reduction bodies can use them
        self.subsets_pairs.extend(subsets_pairs)

        stack = (
            variable_type_map_stack
            if variable_type_map_stack is not None
            else [dict(self.variable_type_map_stack[0])]
        )
        nested = CheckTypeVisitor(
            self.import_namespace,
            file_name,
            self.file_name_mapping,
            stack,
            dict(combined_ns),
            self.subsets_pairs,
        )
        nested.stripped_adversaries = self.stripped_adversaries
        # The copied frames declare the same type names as the frames they
        # copy (F-423): the caller passes copies of this visitor's frames.
        originals = (
            self.variable_type_map_stack
            if variable_type_map_stack is not None
            else self.variable_type_map_stack[:1]
        )
        nested.type_name_frames = [
            (copied, set(self.type_names_declared_in(original)))
            for copied, original in zip(stack, originals)
        ]
        nested.visit(instantiated_scheme)

        self._instantiation_cache[cache_key] = instantiated_scheme
        return instantiated_scheme

    def _check_set_argument_not_optional(  # pylint: disable=too-many-arguments,too-many-positional-arguments
        self,
        location: frog_ast.ASTNode,
        scheme: frog_ast.Instantiable,
        param: frog_ast.Parameter,
        arg: frog_ast.Expression,
        arg_type: PossibleType,
    ) -> None:
        """Refuse an optional type as the argument of a bare ``Set``
        parameter (F-417, ruling of 2026-11-21).

        A value of an abstract set is never None: the checker refuses
        ``x == None`` for ``x : K``, and Dead Null Guard Elimination reads such
        a value as never None. A lemma proved for an abstract ``K`` therefore
        holds only for sets without None, so no ``Set`` may stand for ``T?``.
        The argument is read through ``let:`` and member aliases."""
        if param.type != frog_ast.SetType() or not isinstance(arg_type, frog_ast.Type):
            return
        value = self._value_in_type(arg)
        if value is not None:
            # F-423: a Set parameter stands for a type, not a value.
            named = (
                f"is a value of type {value[1]}"
                if value[0] is arg
                else f"names the value {value[0]} of type {value[1]}"
            )
            self.print_error(
                location,
                f"Argument {arg} for the Set parameter '{param.name}' of"
                f" {scheme.name} {named}, not a type",
            )
            return
        resolved = self._resolve_type_alias(arg_type)
        if isinstance(resolved, frog_ast.NoneExpression) or isinstance(
            self._resolve_type_alias(arg) if isinstance(arg, frog_ast.Type) else arg,
            frog_ast.NoneExpression,
        ):
            # F-421: the literal None is a value, not a type, although its AST
            # class also counts as a Type.
            self.print_error(
                location,
                f"Argument {arg} for the Set parameter '{param.name}' of"
                f" {scheme.name} is None, which is a value, not a type",
            )
            return
        if isinstance(resolved, frog_ast.OptionalType):
            self.print_error(
                location,
                f"Argument {arg} for the Set parameter '{param.name}' of"
                f" {scheme.name} is the optional type {resolved}: a Set"
                " parameter may not be instantiated with an optional type",
            )

    def _get_file_name_from_instantiable(self, name: str) -> str:
        return (
            self.file_name_mapping[name]
            if name in self.file_name_mapping
            else self.file_name
        )

    def leave_func_call(self, func_call: frog_ast.FuncCall) -> None:
        if (
            isinstance(func_call.func, frog_ast.Variable)
            and func_call.func.name in self.import_namespace
        ):
            definition = self.import_namespace[func_call.func.name]
            if isinstance(definition, frog_ast.GameFile):
                # GameFile: instantiate and get type from first game
                instantiated = proof_engine.instantiate(
                    definition.games[0],
                    func_call.args,
                    self.instantiation_namespace,
                    arg_types=self._argument_types(func_call.args),
                )
                self.ast_type_map.set(
                    func_call,
                    get_type_from_instantiable(func_call.func.name, instantiated),
                )
            elif isinstance(definition, frog_ast.Game):
                # Game (including Reduction helpers)
                instantiated = proof_engine.instantiate(
                    definition,
                    func_call.args,
                    self.instantiation_namespace,
                    arg_types=self._argument_types(func_call.args),
                )
                self.ast_type_map.set(
                    func_call,
                    get_type_from_instantiable(func_call.func.name, instantiated),
                )
            elif isinstance(definition, (frog_ast.Scheme, frog_ast.Primitive)):
                instantiated_scheme = self._check_instantiation(
                    func_call,
                    definition,
                    func_call.args,
                    self._get_file_name_from_instantiable(func_call.func.name),
                )
                self.ast_type_map.set(
                    func_call,
                    get_type_from_instantiable(
                        func_call.func.name, instantiated_scheme
                    ),
                )
            else:
                self.print_error(
                    func_call,
                    "Should be a scheme, primitive, or game",
                )
        else:
            func_call_type = self.get_type_from_ast(func_call.func)
            if isinstance(func_call_type, frog_ast.FunctionType):
                # Resolve aliases in domain/range (e.g., Set parameters
                # used as type arguments: Function<D, R>)
                resolved_rf = self._resolve_type_alias(func_call_type)
                if isinstance(resolved_rf, frog_ast.FunctionType):
                    func_call_type = resolved_rf
                if len(func_call.args) != 1:
                    self.print_error(
                        func_call, "Function call requires exactly 1 argument"
                    )
                    return
                arg_type = self.get_type_from_ast(func_call.args[0])
                if not self.check_types(func_call_type.domain_type, arg_type):
                    self.print_error(
                        func_call,
                        f"{func_call.args[0]} has type {self._format_type_with_alias(arg_type)},"
                        f" expected {func_call_type.domain_type}",
                    )
                self.ast_type_map.set(func_call, func_call_type.range_type)
                return
            func_call_signature = func_call_type
            if not isinstance(func_call_signature, frog_ast.MethodSignature):
                self.print_error(
                    func_call,
                    f"Cannot resolve method signature for '{func_call.func}'",
                )
                return
            if len(func_call_signature.parameters) != len(func_call.args):
                self.print_error(
                    func_call,
                    f"Expected {len(func_call_signature.parameters)} argument(s),"
                    f" got {len(func_call.args)}",
                )
            arg_types = [self.get_type_from_ast(arg) for arg in func_call.args]

            for index, arg_type in enumerate(arg_types):
                declared_type = func_call_signature.parameters[index].type
                if not self.check_types(declared_type, arg_type):
                    param_name = func_call_signature.parameters[index].name
                    self.print_error(
                        func_call,
                        f"{func_call.args[index]} has type"
                        f" {self._format_type_with_alias(arg_type)},"
                        f" expected {declared_type}"
                        f" (parameter '{param_name}'"
                        f" of {func_call_signature.name})",
                    )
            self.ast_type_map.set(func_call, func_call_signature.return_type)


class _FieldAccessFlattener(visitors.Transformer):
    """Replace FieldAccess(Variable("G"), "lambda") with Variable("G.lambda")."""

    def transform_field_access(
        self, field_access: frog_ast.FieldAccess
    ) -> frog_ast.ASTNode:
        if isinstance(field_access.the_object, frog_ast.Variable):
            result = frog_ast.Variable(
                f"{field_access.the_object.name}.{field_access.name}"
            )
            result.line_num = field_access.line_num
            result.column_num = field_access.column_num
            return result
        return field_access


def get_sympy_expression(the_type: frog_ast.ASTNode) -> Symbol | int | None:
    """Convert an AST numeric expression to a SymPy expression.

    Handles Variable, FieldAccess (flattened to dotted names), Integer,
    BinaryOperation (+, -, *, /), and UnaryOperation (-) without copying
    or mutating the input tree.
    """
    return _ast_to_sympy(the_type)


def _ast_to_sympy(  # pylint: disable=too-many-return-statements
    node: frog_ast.ASTNode,
) -> Symbol | int | None:
    """Read-only recursive extraction of a SymPy expression from an AST node."""
    if isinstance(node, frog_ast.Integer):
        return node.num
    if isinstance(node, frog_ast.Variable):
        return Symbol(node.name)
    if isinstance(node, frog_ast.FieldAccess):
        if isinstance(node.the_object, frog_ast.Variable):
            return Symbol(f"{node.the_object.name}.{node.name}")
        return None
    if isinstance(node, frog_ast.BinaryOperation):
        left = _ast_to_sympy(node.left_expression)
        right = _ast_to_sympy(node.right_expression)
        if left is None or right is None:
            return None
        if node.operator == frog_ast.BinaryOperators.ADD:
            return left + right
        if node.operator == frog_ast.BinaryOperators.SUBTRACT:
            return left - right
        if node.operator == frog_ast.BinaryOperators.MULTIPLY:
            return left * right
        if node.operator == frog_ast.BinaryOperators.DIVIDE:
            return Rational(left, right)
        if (
            node.operator == frog_ast.BinaryOperators.EXPONENTIATE
            and isinstance(right, (int, Integer))
            and right >= 0
        ):
            # ``k ^ 2``, as a folded ``k * k`` is written (F-392).
            return left**right
        return None
    if isinstance(node, frog_ast.UnaryOperation):
        if node.operator == frog_ast.UnaryOperators.MINUS:
            val = _ast_to_sympy(node.expression)
            if val is not None:
                return -val
        return None
    return None


def _deterministic_methods_with_sampling(
    scheme: frog_ast.Scheme,
) -> list[tuple[frog_ast.ASTNode, str]]:
    """Find ``deterministic`` scheme methods whose bodies sample randomness.

    A method annotated ``deterministic`` promises the engine that it always
    returns the same output for the same inputs; many canonicalization passes
    (expression aliasing, call deduplication, field hoisting) trust that promise
    via ``has_nondeterministic_call``. A body containing a ``<-`` / ``<-uniq``
    sample violates it, so the annotation must not be accepted. Returns a list
    of ``(sampling_node, method_name)`` for each violation (one entry per
    sampling statement, in source order).
    """
    violations: list[tuple[frog_ast.ASTNode, str]] = []
    for method in scheme.methods:
        if not method.signature.deterministic:
            continue
        sample_node = visitors.SearchVisitor[frog_ast.Statement](
            lambda n: isinstance(n, (frog_ast.Sample, frog_ast.UniqueSample))
        ).visit(method.block)
        if sample_node is not None:
            violations.append((sample_node, method.signature.name))
    return violations


def _check_scheme_against_primitive(
    scheme: frog_ast.Scheme, primitive: frog_ast.Primitive
) -> list[str]:
    """Check that a scheme correctly implements its primitive's interface.

    Returns a list of human-readable mismatch messages (empty if consistent).
    Stricter than has_matching_methods/has_matching_fields:

    - method modifiers (deterministic, injective) must match exactly,
    - return and parameter types are compared with strict_optional=True
      so a scheme returning T cannot satisfy a primitive declaring T?,
    - field declared types must match.

    Initialize/Finalize methods are skipped (mirroring has_matching_methods).
    """
    errors: list[str] = []

    # Field checks: every primitive field must have a same-name scheme field
    # whose declared type matches.
    scheme_fields_by_name = {field.name: field for field in scheme.fields}
    for prim_field in primitive.fields:
        scheme_field = scheme_fields_by_name.get(prim_field.name)
        if scheme_field is None:
            errors.append(
                f"missing field '{prim_field.name}' required by primitive "
                f"{primitive.name}"
            )
            continue
        if not compare_types(prim_field.type, scheme_field.type):
            errors.append(
                f"field '{prim_field.name}' has type {scheme_field.type} but "
                f"primitive {primitive.name} declares type {prim_field.type}"
            )

    # Method checks: every primitive method (besides Initialize/Finalize) must
    # have a same-name scheme method with matching modifiers and types.
    scheme_methods_by_name = {
        method.signature.name: method.signature for method in scheme.methods
    }
    for prim_method in primitive.methods:
        if prim_method.name in ("Initialize", "Finalize"):
            continue
        scheme_sig = scheme_methods_by_name.get(prim_method.name)
        if scheme_sig is None:
            errors.append(
                f"missing method '{prim_method.name}' required by primitive "
                f"{primitive.name}"
            )
            continue
        if prim_method.deterministic and not scheme_sig.deterministic:
            errors.append(
                f"method '{prim_method.name}' is missing the 'deterministic' "
                f"modifier required by primitive {primitive.name}"
            )
        if scheme_sig.deterministic and not prim_method.deterministic:
            errors.append(
                f"method '{prim_method.name}' has a 'deterministic' modifier "
                f"not declared by primitive {primitive.name}"
            )
        if prim_method.injective and not scheme_sig.injective:
            errors.append(
                f"method '{prim_method.name}' is missing the 'injective' "
                f"modifier required by primitive {primitive.name}"
            )
        if scheme_sig.injective and not prim_method.injective:
            errors.append(
                f"method '{prim_method.name}' has an 'injective' modifier "
                f"not declared by primitive {primitive.name}"
            )
        if not compare_types(
            prim_method.return_type, scheme_sig.return_type, strict_optional=True
        ):
            errors.append(
                f"method '{prim_method.name}' return type {scheme_sig.return_type} "
                f"does not match primitive {primitive.name} return type "
                f"{prim_method.return_type}"
            )
        if len(prim_method.parameters) != len(scheme_sig.parameters):
            errors.append(
                f"method '{prim_method.name}' has {len(scheme_sig.parameters)} "
                f"parameter(s) but primitive {primitive.name} declares "
                f"{len(prim_method.parameters)}"
            )
            continue
        for index, prim_param in enumerate(prim_method.parameters):
            scheme_param = scheme_sig.parameters[index]
            if not compare_types(
                prim_param.type, scheme_param.type, strict_optional=True
            ):
                errors.append(
                    f"method '{prim_method.name}' parameter {index} has type "
                    f"{scheme_param.type} but primitive {primitive.name} declares "
                    f"type {prim_param.type}"
                )

    return errors


def has_matching_methods(
    needed_methods: visitors.InstantiableType, search_through: visitors.InstantiableType
) -> bool | frog_ast.MethodSignature:
    for method in needed_methods.members.values():
        assert isinstance(method, frog_ast.MethodSignature)
        if method.name in ("Initialize", "Finalize"):
            continue

        found = False
        for other_method in search_through.members.values():
            assert isinstance(other_method, frog_ast.MethodSignature)
            if method.name != other_method.name:
                continue
            if not compare_types(method.return_type, other_method.return_type):
                continue
            if len(method.parameters) != len(other_method.parameters):
                continue
            all_methods_same = True
            for index, param in enumerate(method.parameters):
                if not compare_types(param.type, other_method.parameters[index].type):
                    all_methods_same = False
                    break
            if all_methods_same:
                found = True
        if not found:
            return method
    return True


def has_matching_fields(
    needed_primitive: frog_ast.Primitive, scheme: frog_ast.Scheme
) -> bool:
    """Check that every field in the primitive has a corresponding field in the scheme."""
    scheme_field_names = {field.name for field in scheme.fields}
    for field in needed_primitive.fields:
        if field.name not in scheme_field_names:
            return False
    return True


def compare_types(
    declared_type: PossibleType,
    value_type: PossibleType,
    subsets_pairs: Optional[list[tuple[PossibleType, PossibleType]]] = None,
    sympy_subs: Optional[dict[Symbol, Symbol | int]] = None,
    strict_optional: bool = False,
) -> bool:
    if declared_type == value_type:
        return True

    # Check if types are related via requires...subsets constraints.
    # Treated as bidirectional type compatibility since the scheme author
    # asserts the sets are interchangeable in context.
    if subsets_pairs:
        for sub_type, super_type in subsets_pairs:
            # F-422 (defense in depth): a pair with a side that holds an
            # optional type (`Set<BitString<8>?>` included) is refused where
            # the requirement is read; never let one make types compatible.
            if _holds_optional(sub_type) or _holds_optional(super_type):
                continue
            if (value_type == sub_type and declared_type == super_type) or (
                value_type == super_type and declared_type == sub_type
            ):
                return True

    if declared_type == frog_ast.SetType() and isinstance(value_type, frog_ast.Type):
        return True

    if isinstance(declared_type, frog_ast.OptionalType) and isinstance(
        value_type, frog_ast.NoneExpression
    ):
        return True

    if isinstance(declared_type, frog_ast.OptionalType):
        # T? can hold T (relaxation disabled when strict_optional is True)
        if not strict_optional and compare_types(
            declared_type.the_type, value_type, subsets_pairs, sympy_subs
        ):
            return True
        # T? can hold S? if T can hold S
        if isinstance(value_type, frog_ast.OptionalType) and compare_types(
            declared_type.the_type,
            value_type.the_type,
            subsets_pairs,
            sympy_subs,
            strict_optional,
        ):
            return True

    # Normalize Tuple-of-types to ProductType for comparison.
    # Set field aliases like Set Key = [A, B] produce Tuple nodes that may
    # appear in type positions via InstantiationTransformer substitution.
    if isinstance(declared_type, frog_ast.Tuple) and all(
        isinstance(v, frog_ast.Type) for v in declared_type.values
    ):
        declared_type = frog_ast.ProductType(
            [v for v in declared_type.values if isinstance(v, frog_ast.Type)]
        )
    if isinstance(value_type, frog_ast.Tuple) and all(
        isinstance(v, frog_ast.Type) for v in value_type.values
    ):
        value_type = frog_ast.ProductType(
            [v for v in value_type.values if isinstance(v, frog_ast.Type)]
        )

    if isinstance(declared_type, frog_ast.ProductType) and isinstance(
        value_type, frog_ast.ProductType
    ):
        return len(declared_type.types) == len(value_type.types) and all(
            compare_types(d, v, subsets_pairs, sympy_subs)
            for d, v in zip(declared_type.types, value_type.types)
        )

    if isinstance(value_type, visitors.InstantiableType) and (
        declared_type == frog_ast.Variable(value_type.name)
        or declared_type == frog_ast.Variable(value_type.superclass)
    ):
        return True

    if isinstance(declared_type, frog_ast.BitStringType) and isinstance(
        value_type, frog_ast.BitStringType
    ):
        if (
            declared_type.parameterization is not None
            and value_type.parameterization is not None
        ):
            declared_type_expression = get_sympy_expression(
                declared_type.parameterization
            )
            value_type_expression = get_sympy_expression(value_type.parameterization)
            # get_sympy_expression returns a raw Python int for Integer
            # literals; wrap so both sides expose .subs() for the
            # substitution loop below.
            if isinstance(declared_type_expression, int):
                declared_type_expression = Integer(declared_type_expression)
            if isinstance(value_type_expression, int):
                value_type_expression = Integer(value_type_expression)
            if sympy_subs and declared_type_expression != value_type_expression:
                # Apply Int field definitions and requires equalities
                # iteratively until fixed point for transitive chains
                for _ in range(10):
                    prev_d = declared_type_expression
                    prev_v = value_type_expression
                    if declared_type_expression is not None:
                        declared_type_expression = declared_type_expression.subs(  # type: ignore[union-attr]
                            sympy_subs
                        )
                    if value_type_expression is not None:
                        value_type_expression = value_type_expression.subs(  # type: ignore[union-attr]
                            sympy_subs
                        )
                    if (
                        declared_type_expression == prev_d
                        and value_type_expression == prev_v
                    ):
                        break
            return bool(declared_type_expression == value_type_expression)
        return True

    if isinstance(declared_type, frog_ast.ModIntType) and isinstance(
        value_type, frog_ast.ModIntType
    ):
        declared_modulus = get_sympy_expression(declared_type.modulus)
        value_modulus = get_sympy_expression(value_type.modulus)
        if declared_modulus is None or value_modulus is None:
            return declared_type == value_type
        bool_value = declared_modulus == value_modulus
        return bool_value

    if isinstance(declared_type, frog_ast.ModIntType) and isinstance(
        value_type, frog_ast.IntType
    ):
        return True

    # Covariance of Set<_> under element-type coercion: Set<A> accepts Set<B>
    # whenever A accepts B. This mirrors the ModInt/Int coercion above at the
    # set-type level so e.g. passing `{0}` (Set<Int>) where Set<ModInt<q>> is
    # expected type-checks.
    if (
        isinstance(declared_type, frog_ast.SetType)
        and isinstance(value_type, frog_ast.SetType)
        and declared_type.parameterization is not None
        and value_type.parameterization is not None
    ):
        if compare_types(
            declared_type.parameterization,
            value_type.parameterization,
            subsets_pairs,
            sympy_subs,
            strict_optional,
        ):
            return True

    if isinstance(declared_type, frog_ast.GroupElemType) and isinstance(
        value_type, frog_ast.GroupElemType
    ):
        return str(declared_type.group) == str(value_type.group)

    if isinstance(declared_type, frog_ast.FunctionType) and isinstance(
        value_type, frog_ast.FunctionType
    ):
        return compare_types(
            declared_type.domain_type,
            value_type.domain_type,
            subsets_pairs,
            sympy_subs,
            strict_optional,
        ) and compare_types(
            declared_type.range_type,
            value_type.range_type,
            subsets_pairs,
            sympy_subs,
            strict_optional,
        )

    if isinstance(declared_type, frog_ast.ArrayType) and isinstance(
        value_type, frog_ast.ArrayType
    ):
        if not compare_types(
            declared_type.element_type,
            value_type.element_type,
            subsets_pairs,
            sympy_subs,
        ):
            return False
        d_count = get_sympy_expression(declared_type.count)
        v_count = get_sympy_expression(value_type.count)
        if d_count is None or v_count is None:
            return declared_type.count == value_type.count
        # Wrap raw ints so both sides expose .subs() below.
        if isinstance(d_count, int):
            d_count = Integer(d_count)
        if isinstance(v_count, int):
            v_count = Integer(v_count)
        if sympy_subs and d_count != v_count:
            for _ in range(10):
                prev_d, prev_v = d_count, v_count
                d_count = d_count.subs(sympy_subs)  # type: ignore[union-attr]
                v_count = v_count.subs(sympy_subs)  # type: ignore[union-attr]
                if d_count == prev_d and v_count == prev_v:
                    break
        return bool(d_count == v_count)

    return False


def _substitute_type_node(
    node: frog_ast.ASTNode, aliases: dict[str, frog_ast.ASTNode]
) -> frog_ast.ASTNode:
    """Recursively substitute Variable nodes using field aliases."""
    if isinstance(node, frog_ast.Variable) and node.name in aliases:
        return copy.deepcopy(aliases[node.name])
    if isinstance(node, frog_ast.BitStringType) and node.parameterization is not None:
        new_param = _substitute_type_node(node.parameterization, aliases)
        if isinstance(new_param, frog_ast.Expression):
            result = frog_ast.BitStringType(new_param)
            result.line_num = node.line_num
            result.column_num = node.column_num
            return result
    if isinstance(node, frog_ast.OptionalType):
        new_inner = _substitute_type_node(node.the_type, aliases)
        if isinstance(new_inner, frog_ast.Type):
            result_opt = frog_ast.OptionalType(new_inner)
            result_opt.line_num = node.line_num
            result_opt.column_num = node.column_num
            return result_opt
    if isinstance(node, frog_ast.ProductType):
        new_types: list[frog_ast.Type] = []
        for sub in node.types:
            substituted = _substitute_type_node(sub, aliases)
            if isinstance(substituted, frog_ast.Type):
                new_types.append(substituted)
        result_prod = frog_ast.ProductType(new_types)
        result_prod.line_num = node.line_num
        result_prod.column_num = node.column_num
        return result_prod
    if isinstance(node, frog_ast.BinaryOperation):
        new_left = _substitute_type_node(node.left_expression, aliases)
        new_right = _substitute_type_node(node.right_expression, aliases)
        if isinstance(new_left, frog_ast.Expression) and isinstance(
            new_right, frog_ast.Expression
        ):
            result_bin = frog_ast.BinaryOperation(node.operator, new_left, new_right)
            result_bin.line_num = node.line_num
            result_bin.column_num = node.column_num
            return result_bin
    if isinstance(node, frog_ast.UnaryOperation):
        new_operand = _substitute_type_node(node.expression, aliases)
        if isinstance(new_operand, frog_ast.Expression):
            result_un = frog_ast.UnaryOperation(node.operator, new_operand)
            result_un.line_num = node.line_num
            result_un.column_num = node.column_num
            return result_un
    if isinstance(node, frog_ast.ModIntType):
        new_modulus = _substitute_type_node(node.modulus, aliases)
        if isinstance(new_modulus, frog_ast.Expression):
            result_mi = frog_ast.ModIntType(new_modulus)
            result_mi.line_num = node.line_num
            result_mi.column_num = node.column_num
            return result_mi
    if isinstance(node, frog_ast.GroupElemType):
        new_group = _substitute_type_node(node.group, aliases)
        if isinstance(new_group, frog_ast.Expression):
            result_ge = frog_ast.GroupElemType(new_group)
            result_ge.line_num = node.line_num
            result_ge.column_num = node.column_num
            return result_ge
    if isinstance(node, frog_ast.FieldAccess):
        new_obj = _substitute_type_node(node.the_object, aliases)
        if isinstance(new_obj, frog_ast.Expression):
            result_fa = frog_ast.FieldAccess(new_obj, node.name)
            result_fa.line_num = node.line_num
            result_fa.column_num = node.column_num
            return result_fa
    return node


def _substitute_field_aliases(
    sig: frog_ast.MethodSignature, aliases: dict[str, frog_ast.ASTNode]
) -> frog_ast.MethodSignature:
    """Return a copy of a MethodSignature with field aliases substituted."""
    new_params: list[frog_ast.Parameter] = []
    for param in sig.parameters:
        new_type: frog_ast.Type = param.type
        substituted = _substitute_type_node(param.type, aliases)
        if isinstance(substituted, frog_ast.Type):
            new_type = substituted
        new_param = frog_ast.Parameter(new_type, param.name)
        new_param.line_num = param.line_num
        new_param.column_num = param.column_num
        new_params.append(new_param)
    new_return: frog_ast.Type = sig.return_type
    substituted_ret = _substitute_type_node(sig.return_type, aliases)
    if isinstance(substituted_ret, frog_ast.Type):
        new_return = substituted_ret
    new_sig = frog_ast.MethodSignature(sig.name, new_return, new_params)
    new_sig.line_num = sig.line_num
    new_sig.column_num = sig.column_num
    return new_sig


def get_type_from_instantiable(
    name: str, instantiable: frog_ast.Instantiable, just_methods: bool = False
) -> visitors.InstantiableType:
    type_dict: dict[str, frog_ast.ASTNode] = {}
    if not just_methods:
        for field in instantiable.fields:
            to_set_to: frog_ast.ASTNode | None = (
                field.type if field.type != frog_ast.SetType() else field.value
            )
            if to_set_to is None:
                print_error(instantiable, "Set fields must have corresponding value")
                sys.exit(1)
            # Convert Tuple of types to ProductType for Set field aliases
            if (
                isinstance(to_set_to, frog_ast.Tuple)
                and to_set_to.values
                and all(isinstance(v, frog_ast.Type) for v in to_set_to.values)
            ):
                to_set_to = frog_ast.ProductType(
                    [v for v in to_set_to.values if isinstance(v, frog_ast.Type)]
                )
            type_dict[field.name] = to_set_to
    # Build substitution map from Set field aliases (e.g., "Key" -> Variable("KeySpace"))
    field_aliases: dict[str, frog_ast.ASTNode] = {}
    if not just_methods:
        for field in instantiable.fields:
            if field.type == frog_ast.SetType() and field.value is not None:
                field_aliases[field.name] = type_dict[field.name]

    for method in instantiable.methods:
        if isinstance(method, frog_ast.MethodSignature):
            type_dict[method.name] = method
        else:
            type_dict[method.signature.name] = method.signature

    # Apply field alias substitution to method signatures so that e.g.
    # a method expecting Variable("Key") becomes Variable("KeySpace")
    if field_aliases:
        for key, value in type_dict.items():
            if isinstance(value, frog_ast.MethodSignature):
                type_dict[key] = _substitute_field_aliases(value, field_aliases)

    superclass = (
        instantiable.primitive_name if isinstance(instantiable, frog_ast.Scheme) else ""
    )
    set_aliases = frozenset(
        field.name
        for field in ([] if just_methods else instantiable.fields)
        if field.type == frog_ast.SetType()
    )

    return visitors.InstantiableType(name, type_dict, superclass, set_aliases)
