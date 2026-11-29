# -*- coding: utf-8 -*-

import os
import math
import arcpy


""" SHARED FUNCTIONS (used by both Nighttime and Daytime classes) """

# Numeric field types accepted as population counts
NUMERIC_FIELD_TYPES = ["Double", "Integer", "SmallInteger", "BigInteger", "Single"]


def check_grid_size(param_GridSize):
    """Error message at zero/negative grid size value or Unknown unit (Grid Cell Size parameter)"""
    Grid_Size = param_GridSize.valueAsText
    if Grid_Size is None:
        return
    Grid_Size_value_raw, Grid_Size_unit = Grid_Size.split(" ")
    if float(Grid_Size_value_raw.replace(',', '.')) <= 0:
        param_GridSize.setErrorMessage("Grid Cell size cannot be zero or negative!")
    # Disabling the use of Unknown unit in Grid Cell Size Areal Unit Field
    if str(Grid_Size_unit) == "Unknown":
        param_GridSize.setErrorMessage("The use of the \"Unknown\" unit is not allowed within this toolbox. Choose a different spatial unit.")


def check_projection(param_Layer, layer_name, param_SpatialReference):
    """Check Input Layer projection mismatch with defined Spatial Reference"""
    if not param_Layer.valueAsText or not param_SpatialReference.valueAsText or not arcpy.Exists(param_Layer.valueAsText):
        return
    SR_InputLayer = arcpy.Describe(param_Layer.valueAsText).spatialReference.name
    SR_Field = arcpy.SpatialReference()
    SR_Field.loadFromString(param_SpatialReference.valueAsText)
    if SR_InputLayer != SR_Field.name:
        param_Layer.setErrorMessage(str(layer_name) + "'s projection mismatch with defined Spatial Reference.")


def check_count_field(param_Layer, param_Field, field_name):
    """Check Population Count Field type (numeric only)"""
    if not param_Layer.valueAsText or not param_Field.valueAsText or not arcpy.Exists(param_Layer.valueAsText):
        return
    fields = arcpy.ListFields(param_Layer.valueAsText, param_Field.valueAsText)
    if fields and fields[0].type not in NUMERIC_FIELD_TYPES:
        param_Field.setErrorMessage(str(field_name) + " must be in Integer, Float or Double format.")


def reset_field_onLayerChange(param_Layer, param_Field):
    """Remove field value if Input Layer changed and the field does not exist in the new layer
    (the field stays when both are set at once - Python scripts, ModelBuilder)"""
    if param_Layer.altered and not param_Layer.hasBeenValidated and param_Field.valueAsText:
        if not param_Layer.valueAsText or not arcpy.Exists(param_Layer.valueAsText) or not arcpy.ListFields(param_Layer.valueAsText, param_Field.valueAsText):
            param_Field.value = None


def grid_cell_size_m(Grid_Size):
    """Conversion of the Grid Cell Size (areal unit) to the length of the cell side in meters (raster cell size)"""
    Grid_Size_value_raw, Grid_Size_unit = Grid_Size.split(" ")
    return math.sqrt(float(Grid_Size_value_raw.replace(',', '.')) * arcpy.ArealUnitConversionFactor(from_unit=Grid_Size_unit, to_unit="SquareMeters"))


def prepare_grid(TargetAreaPolygon, CustomGridEnable, CustomGridLayer, Grid_Size, Grid_ShapeType, Grid_SpatialReference, TempWorkspace):
    """Generate a grid by user-defined criteria (or use custom grid) and keep only cells intersecting the Target Area"""
    if CustomGridEnable:
        if not CustomGridLayer:
            arcpy.AddError("Invalid or missing Custom Grid layer.")
            raise arcpy.ExecuteError()
        grid_default = CustomGridLayer
        arcpy.AddMessage("Custom grid successfully loaded.")
    else:
        grid_default = arcpy.management.GenerateTessellation(os.path.join(TempWorkspace, "Grid"), Extent=arcpy.Describe(TargetAreaPolygon).extent,
                                      Size=Grid_Size, Shape_Type=Grid_ShapeType.upper().replace(" ", "_"),
                                      H3_Resolution=7, Spatial_Reference=Grid_SpatialReference)[0]
        arcpy.AddMessage("Grid (Size = " + Grid_Size + ", Shape Type = " + Grid_ShapeType + ") successfully generated.")

    # Select grid cells which have intersect with Target Area Polygon only and save
    # (own layer = the selection of the user's layer in the map stays untouched)
    grid_layer = arcpy.management.MakeFeatureLayer(grid_default, "grid_layer")[0]
    arcpy.management.SelectLayerByLocation(grid_layer, overlap_type="INTERSECT", select_features=TargetAreaPolygon, selection_type="NEW_SELECTION")
    grid_adjusted = arcpy.management.CopyFeatures(grid_layer, os.path.join(TempWorkspace, "Grid_TargetArea"))[0]
    arcpy.management.Delete(grid_layer)
    if not CustomGridEnable:
        arcpy.management.Delete(grid_default)

    # Unique cell ID (joining of partial aggregations by ID instead of Union)
    arcpy.management.CalculateField(grid_adjusted, "GridID", "!" + arcpy.Describe(grid_adjusted).OIDFieldName + "!", "PYTHON3", field_type="LONG")
    arcpy.AddMessage("Grid adjusted to Target Area (" + str(int(arcpy.management.GetCount(grid_adjusted)[0])) + " cells).")
    return grid_adjusted


def prepare_points(InputLayer, TargetAreaPolygon, name, TempWorkspace):
    """Input Layer Clip to Target Area; polygon input (e.g. 100 m grid of workers) is converted to points (cell centres) first"""
    if arcpy.Describe(InputLayer).shapeType == "Polygon":
        InputLayer = arcpy.management.FeatureToPoint(InputLayer, os.path.join(TempWorkspace, "Points_" + name), "INSIDE")[0]
        arcpy.AddMessage("Polygon layer \"" + name + "\" converted to points (cell centres).")
    return arcpy.analysis.Clip(InputLayer, TargetAreaPolygon, os.path.join(TempWorkspace, "Clip_" + name))[0]


def aggregate_to_grid(grid_adjusted, InputLayer, CountField, TargetAreaPolygon, name, TempWorkspace):
    """Partial Aggregation (Summarize Within) of one input layer; returns {GridID: sum} and the totals for control"""
    clip_InputLayer = prepare_points(InputLayer, TargetAreaPolygon, name, TempWorkspace)
    total_input = sum(row[0] or 0 for row in arcpy.da.SearchCursor(clip_InputLayer, [CountField]))

    aggregation = arcpy.analysis.SummarizeWithin(grid_adjusted, clip_InputLayer, os.path.join(TempWorkspace, "SummarizeWithin_" + name),
                           "KEEP_ALL", [[CountField, 'SUM']],
                           "NO_SHAPE_SUM")[0]
    sum_field = [f.name for f in arcpy.ListFields(aggregation) if f.name.lower() == ("sum_" + CountField).lower()][0]
    values = {row[0]: (row[1] or 0) for row in arcpy.da.SearchCursor(aggregation, ["GridID", sum_field])}

    arcpy.management.Delete(clip_InputLayer)
    arcpy.management.Delete(aggregation)
    return values, total_input, sum(values.values())


def write_output(grid_adjusted, OutputType, Workspace, OutputName, CellSize):
    """Save the result in vector or raster form to the output Geodatabase"""
    output_path = os.path.join(Workspace, OutputName)
    if arcpy.Exists(output_path):
        arcpy.management.Delete(output_path)
    if OutputType == "Vector":
        arcpy.management.DeleteField(grid_adjusted, ["GridID"])
        arcpy.management.CopyFeatures(grid_adjusted, output_path)
        arcpy.AddMessage("The vector output \"" + OutputName + "\" is available in the output Geodatabase.")
    else:
        arcpy.conversion.FeatureToRaster(grid_adjusted, "Population", output_path, CellSize)
        arcpy.AddMessage("The raster output \"" + OutputName + "\" is available in the output Geodatabase (cell size " + str(round(CellSize, 2)) + " m).")
    arcpy.management.Delete(grid_adjusted)
    return output_path


def raster_cell_size(CustomGridEnable, grid_adjusted, Grid_Size):
    """Raster cell size: from Grid Cell Size, or from the mean cell area of the custom grid (Grid Cell Size is disabled then)"""
    if CustomGridEnable:
        areas = [row[0] for row in arcpy.da.SearchCursor(grid_adjusted, ["SHAPE@AREA"])]
        return math.sqrt(sum(areas) / len(areas))
    return grid_cell_size_m(Grid_Size)


def add_to_map(output_path):
    """Add output to display (map) - only when running inside ArcGIS Pro with an open map"""
    try:
        aprx = arcpy.mp.ArcGISProject("CURRENT")
        current_map_project = aprx.activeMap or aprx.listMaps()[0]
        current_map_project.addDataFromPath(output_path)
    except Exception:
        arcpy.AddMessage("Output was not added to the map (no open map in the current project).")


class Toolbox:
    def __init__(self):
        self.label = "Population Grid"
        self.alias = "POGCZ"

        # List of tool classes associated with this toolbox
        self.tools = [NighttimePopulation, DaytimePopulation]


class NighttimePopulation:
    def __init__(self):
        self.label = "Nighttime Population"
        self.description = "A tool for generating of the Nighttime variant of the population grid in raster or vector form based on user-defined criteria.\nPotential input data suitable for the Czech environment can be the \"Budovy s číslem domu a vchody\" layers and its data on the permanent or habitual residence of persons, including foreigners, as part of the Register of Census Districts and Buildings (Registr sčítacích obvodů a budov; abbreviated as RSO), which is administered and provided by the Czech Statistical Office."

    def getParameterInfo(self):
        """ PARAMETERS DEFINITION """

        """ Input Feature Layer """
        param_PopulationFeatureLayer = arcpy.Parameter(displayName="Population Layer (Point or Polygon Layer)",
                            name="population_layer",
                            datatype="GPFeatureLayer",
                            parameterType="Required",
                            direction="Input")
        # Point data (or polygons, e.g. already gridded data - converted to cell centres)
        param_PopulationFeatureLayer.filter.list = ["Point", "Polygon"]


        """ Population Count Field """
        param_PopulationCountField = arcpy.Parameter(displayName="Population Count (Field)",
                            name="population_count_field",
                            datatype="Field",
                            parameterType="Required",
                            direction="Input")
        # Show a list of PopulationFeatureLayer's attributes
        param_PopulationCountField.parameterDependencies = [param_PopulationFeatureLayer.name]
        param_PopulationCountField.filter.list = ["Short", "Long", "BigInteger", "Float", "Double"]


        """ Target Area Polygon """
        param_TargetAreaPolygon = arcpy.Parameter(displayName="Target Area (Polygon Layer)",
                            name="target_area_polygon",
                            datatype="GPFeatureLayer",
                            parameterType="Required",
                            direction="Input")
        # Only for polygon data
        param_TargetAreaPolygon.filter.list = ["Polygon"]

        """ Enable Custom Grid Option """
        param_CustomGrid_Enable = arcpy.Parameter(displayName="Enable Custom Grid Layer",
                            name="enable_custom_grid_layer",
                            datatype="GPBoolean",
                            parameterType="Optional",
                            direction="Input")
        param_CustomGrid_Enable.value = False


        """ Custom Grid Layer """
        param_CustomGridLayer = arcpy.Parameter(displayName="Custom Grid Layer (Polygon Layer)",
                            name="custom_grid_layer",
                            datatype="GPFeatureLayer",
                            parameterType="Optional",
                            direction="Input")
        # Only for polygon data
        param_CustomGridLayer.filter.list = ["Polygon"]

        """ Grid Cell Size """
        param_GridCellSize = arcpy.Parameter(displayName="Grid Cell Size",
                            name="grid_cell_size",
                            datatype="GPArealUnit",
                            parameterType="Required",
                            direction="Input")
        # Default value (1 SqKm)
        param_GridCellSize.value = "1 SquareKilometers"


        """ Grid Shape Type """
        param_GridShapeType = arcpy.Parameter(displayName="Grid Cell Shape",
                            name="grid_shape_type",
                            datatype="GPString",
                            parameterType="Required",
                            direction="Input")
        # Set a value list of grid shape types
        param_GridShapeType.filter.type = "ValueList"
        param_GridShapeType.filter.list = ["Square", "Triangle", "Hexagon", "Transverse Hexagon", "Diamond"]
        # Default value (0=Square)
        param_GridShapeType.value = param_GridShapeType.filter.list[0]


        """ Spatial Reference """
        param_SpatialReference = arcpy.Parameter(displayName="Spatial Reference",
                            name="spatial_reference",
                            datatype="GPSpatialReference",
                            parameterType="Required",
                            direction="Input")
        # Default value (5514=S-JTSK_Krovak_East_North)
        param_SpatialReference.value = arcpy.SpatialReference(5514)


        """ Output Geodatabase """
        param_Workspace = arcpy.Parameter(displayName="Output Geodatabase",
                            name="output_workspace",
                            datatype="DEWorkspace",
                            parameterType="Required",
                            direction="Input")
        # Allow to select Geodatabase path only
        param_Workspace.filter.list = ["Local Database"]


        """ Output Type """
        param_OutputType = arcpy.Parameter(displayName="Output Type",
                            name="output_type",
                            datatype="GPString",
                            parameterType="Required",
                            direction="Input")
        # Set a value list of output types
        param_OutputType.filter.type = "ValueList"
        param_OutputType.filter.list = ["Raster", "Vector"]
        # Default value (0=Raster)
        param_OutputType.value = param_OutputType.filter.list[0]


        """ Output Feature Class Name """
        param_OutputName = arcpy.Parameter(displayName="Output Name",
                            name="output_name",
                            datatype="GPString",
                            parameterType="Required",
                            direction="Input")
        # Default output filename
        param_OutputName.value = "PopulationGrid_Nighttime"

        """ Active parameters array """
        params = [param_PopulationFeatureLayer, param_PopulationCountField, param_TargetAreaPolygon,
                  param_CustomGrid_Enable, param_CustomGridLayer, param_GridCellSize,
                  param_GridShapeType, param_SpatialReference, param_Workspace, param_OutputType, param_OutputName]
        return params

    def isLicensed(self):
        """Set whether the tool is licensed to execute."""
        return True

    def updateParameters(self, parameters):
        """Modifying the values and properties of parameters before internal validation (when the parameter is changed)"""
        # Re-change Population Count Field value if altered Input Feature Layer
        reset_field_onLayerChange(parameters[0], parameters[1])

        # If the custom grid option checked, activate the custom grid layer field and deactivate parameter fields for generating a new grid
        CustomGridEnable = bool(parameters[3].value)
        parameters[4].enabled = CustomGridEnable
        parameters[5].enabled = not CustomGridEnable
        parameters[6].enabled = not CustomGridEnable
        return

    def updateMessages(self, parameters):
        """Additional field check (invoked after changing the value in the corresponding field)"""
        check_grid_size(parameters[5])

        # Input Layers projection mismatch checks
        check_projection(parameters[0], "Population Layer", parameters[7])
        check_projection(parameters[2], "Target Area Polygon", parameters[7])
        if parameters[3].value:
            check_projection(parameters[4], "Custom Grid Layer", parameters[7])
            if parameters[3].hasBeenValidated and not parameters[4].valueAsText:
                parameters[4].setErrorMessage("Custom Grid Layer must be set if the custom grid option is enabled.")

        # Check Population Count Field type
        check_count_field(parameters[0], parameters[1], "Population Count Field")
        return

    def execute(self, parameters, messages):
        """Performing a set of actions in GIS after clicking the RUN button"""
        arcpy.env.overwriteOutput = True

        # Load variables
        InputFeatureLayer = parameters[0].valueAsText
        PopulationCountField = parameters[1].valueAsText
        TargetAreaPolygon = parameters[2].valueAsText
        CustomGridEnable = bool(parameters[3].value)
        CustomGridLayer = parameters[4].valueAsText
        Grid_Size = parameters[5].valueAsText
        Grid_ShapeType = parameters[6].valueAsText
        Grid_SpatialReference = parameters[7].value # Reference for all layers used!
        Workspace = parameters[8].valueAsText
        OutputType = parameters[9].valueAsText
        OutputName = parameters[10].valueAsText
        arcpy.AddMessage("The configuration loading was successful.")

        # Set a workspace (support layers go to the scratch Geodatabase, not to the output one)
        arcpy.env.workspace = Workspace
        arcpy.env.outputCoordinateSystem = Grid_SpatialReference
        TempWorkspace = arcpy.env.scratchGDB
        arcpy.AddMessage("The workspace \"" + Workspace + "\" has been set up.")

        # Grid
        grid_adjusted = prepare_grid(TargetAreaPolygon, CustomGridEnable, CustomGridLayer, Grid_Size, Grid_ShapeType, Grid_SpatialReference, TempWorkspace)

        # Aggregation
        values, total_input, total_grid = aggregate_to_grid(grid_adjusted, InputFeatureLayer, PopulationCountField, TargetAreaPolygon, "Population", TempWorkspace)
        arcpy.management.AddField(grid_adjusted, "Population", "DOUBLE")
        with arcpy.da.UpdateCursor(grid_adjusted, ["GridID", "Population"]) as cursor:
            for row in cursor:
                row[1] = values.get(row[0], 0)
                cursor.updateRow(row)
        arcpy.AddMessage("Aggregation completed (population in Target Area: " + str(round(total_input, 1)) + ", aggregated to grid: " + str(round(total_grid, 1)) + ").")
        if abs(total_input - total_grid) > 0.5:
            arcpy.AddWarning("The aggregated total differs from the input total - some points lie outside the grid or on the boundary of two cells.")

        # Output (vector / raster) and display
        CellSize = raster_cell_size(CustomGridEnable, grid_adjusted, Grid_Size)
        output_path = write_output(grid_adjusted, OutputType, Workspace, OutputName, CellSize)
        add_to_map(output_path)
        return

    def postExecute(self, parameters):
        """This method takes place after outputs are processed and
        added to the display."""
        return


class DaytimePopulation:
    def __init__(self):
        self.label = "Daytime Population"
        self.description = "A tool for generating of the Daytime variant of the population grid in raster or vector form based on user-defined criteria.\nThe workers enter as a single layer of workers by place of work (including teachers and staff of educational institutions), e.g. the workplace layer of Czechia (layer A or B)."

        # Partial population states: (index of the Enable parameter, label, name of the output field)
        # Layer parameter = index + 1, Count field parameter = index + 2
        self.layers = [(0, "Economically Inactive and Unemployed Population", "Pop_Inactive"),
                       (3, "Workers", "Pop_Workers"),
                       (6, "Children and Students", "Pop_Students"),
                       (9, "Elderly Population", "Pop_Elderly")]

    def getParameterInfo(self):
        """ PARAMETERS DEFINITION """

        """ Enable Economically inactive and Unemployed Population Layer """
        param_EcoInactivePopulation_Enable = arcpy.Parameter(displayName="Enable Economically Inactive and Unemployed Population Layer",
                            name="enable_eco_inactive_population_layer",
                            datatype="GPBoolean",
                            parameterType="Optional",
                            direction="Input")
        param_EcoInactivePopulation_Enable.value = True


        """ Economically inactive and Unemployed Population Layer """
        param_EcoInactivePopulationFeatureLayer = arcpy.Parameter(displayName="Economically Inactive and Unemployed Population (Point Layer)",
                            name="eco_inactive_population_layer",
                            datatype="GPFeatureLayer",
                            parameterType="Optional",
                            direction="Input")
        # Point data (or polygons - converted to cell centres)
        param_EcoInactivePopulationFeatureLayer.filter.list = ["Point", "Polygon"]


        """ Economically inactive and Unemployed Population Count Field """
        param_EcoInactivePopulationCountField = arcpy.Parameter(displayName="Number of Economically Inactive and Unemployed Population (Field)",
                            name="eco_inactive_population_field",
                            datatype="Field",
                            parameterType="Optional",
                            direction="Input")
        # Show a list of EcoInactivePopulationFeatureLayer's attributes
        param_EcoInactivePopulationCountField.parameterDependencies = [param_EcoInactivePopulationFeatureLayer.name]
        param_EcoInactivePopulationCountField.filter.list = ["Short", "Long", "BigInteger", "Float", "Double"]

        """ Enable Workers Layer """
        param_Workers_Enable = arcpy.Parameter(displayName="Enable Workers Layer",
                            name="enable_working_population_employees_layer",
                            datatype="GPBoolean",
                            parameterType="Optional",
                            direction="Input")
        param_Workers_Enable.value = False


        """ Workers Layer (workers by place of work, incl. teachers and staff of educational institutions) """
        param_WorkersLayer = arcpy.Parameter(displayName="Workers by Place of Work (Point or Polygon Layer)",
                            name="working_population_employees_layer",
                            datatype="GPFeatureLayer",
                            parameterType="Optional",
                            direction="Input")
        # Point layer of workplaces or 100 m grid of workers (polygons - converted to cell centres)
        param_WorkersLayer.filter.list = ["Point", "Polygon"]


        """ Number of Workers Field """
        param_WorkersField = arcpy.Parameter(displayName="Number of Workers (Field)",
                            name="working_population_employees_field",
                            datatype="Field",
                            parameterType="Optional",
                            direction="Input")
        # Show a list of WorkersLayer's attributes
        param_WorkersField.parameterDependencies = [param_WorkersLayer.name]
        param_WorkersField.filter.list = ["Short", "Long", "BigInteger", "Float", "Double"]

        """ Enable Children and Students Layer """
        param_ChildrenStudents_Enable = arcpy.Parameter(displayName="Enable Children and Students Layer",
                            name="enable_children_students_layer",
                            datatype="GPBoolean",
                            parameterType="Optional",
                            direction="Input")
        param_ChildrenStudents_Enable.value = False


        """ Children and Students Point Layer """
        param_ChildrenStudentsLayer = arcpy.Parameter(displayName="Children and Students (Point Layer)",
                            name="children_students_layer",
                            datatype="GPFeatureLayer",
                            parameterType="Optional",
                            direction="Input")
        # Point data (or polygons - converted to cell centres)
        param_ChildrenStudentsLayer.filter.list = ["Point", "Polygon"]


        """ Number of Children and Students Field """
        param_ChildrenStudentsField = arcpy.Parameter(displayName="Number of Children and Students in Educational Institutions (Field)",
                            name="children_students_field",
                            datatype="Field",
                            parameterType="Optional",
                            direction="Input")
        # Show a list of ChildrenStudentsLayer's attributes
        param_ChildrenStudentsField.parameterDependencies = [param_ChildrenStudentsLayer.name]
        param_ChildrenStudentsField.filter.list = ["Short", "Long", "BigInteger", "Float", "Double"]


        """ Enable Elderly Population Layer """
        param_Retirees_Enable = arcpy.Parameter(displayName="Enable Elderly Population Layer",
                            name="enable_retirees_layer",
                            datatype="GPBoolean",
                            parameterType="Optional",
                            direction="Input")
        param_Retirees_Enable.value = False


        """ Elderly Population Layer """
        param_RetireesLayer = arcpy.Parameter(displayName="Elderly Population (Point Layer)",
                            name="retirees_layer",
                            datatype="GPFeatureLayer",
                            parameterType="Optional",
                            direction="Input")
        # Point data (or polygons - converted to cell centres)
        param_RetireesLayer.filter.list = ["Point", "Polygon"]


        """ Number of Retirees Field """
        param_RetireesField = arcpy.Parameter(displayName="Number of Pensioners/Retirees (Field)",
                            name="retirees_field",
                            datatype="Field",
                            parameterType="Optional",
                            direction="Input")
        # Show a list of RetireesLayer's attributes
        param_RetireesField.parameterDependencies = [param_RetireesLayer.name]
        param_RetireesField.filter.list = ["Short", "Long", "BigInteger", "Float", "Double"]


        """ Target Area Polygon """
        param_TargetAreaPolygon = arcpy.Parameter(displayName="Target Area (Polygon Layer)",
                            name="target_area_polygon",
                            datatype="GPFeatureLayer",
                            parameterType="Required",
                            direction="Input")
        # Only for polygon data
        param_TargetAreaPolygon.filter.list = ["Polygon"]

        """ Enable Custom Grid Option """
        param_CustomGrid_Enable = arcpy.Parameter(displayName="Enable Custom Grid Layer",
                            name="enable_custom_grid_layer",
                            datatype="GPBoolean",
                            parameterType="Optional",
                            direction="Input")
        param_CustomGrid_Enable.value = False


        """ Custom Grid Layer """
        param_CustomGridLayer = arcpy.Parameter(displayName="Custom Grid Layer (Polygon Layer)",
                            name="custom_grid_layer",
                            datatype="GPFeatureLayer",
                            parameterType="Optional",
                            direction="Input")
        # Only for polygon data
        param_CustomGridLayer.filter.list = ["Polygon"]


        """ Grid Cell Size """
        param_GridCellSize = arcpy.Parameter(displayName="Grid Cell Size",
                            name="grid_cell_size",
                            datatype="GPArealUnit",
                            parameterType="Required",
                            direction="Input")
        # Default value (1 SqKm)
        param_GridCellSize.value = "1 SquareKilometers"


        """ Grid Shape Type """
        param_GridShapeType = arcpy.Parameter(displayName="Grid Cell Shape",
                            name="grid_shape_type",
                            datatype="GPString",
                            parameterType="Required",
                            direction="Input")
        # Set a value list of grid shape types
        param_GridShapeType.filter.type = "ValueList"
        param_GridShapeType.filter.list = ["Square", "Triangle", "Hexagon", "Transverse Hexagon", "Diamond"]
        # Default value (0=Square)
        param_GridShapeType.value = param_GridShapeType.filter.list[0]


        """ Spatial Reference """
        param_SpatialReference = arcpy.Parameter(displayName="Spatial Reference",
                            name="spatial_reference",
                            datatype="GPSpatialReference",
                            parameterType="Required",
                            direction="Input")
        # Default value (5514=S-JTSK_Krovak_East_North)
        param_SpatialReference.value = arcpy.SpatialReference(5514)


        """ Output Geodatabase """
        param_Workspace = arcpy.Parameter(displayName="Output Geodatabase",
                            name="output_workspace",
                            datatype="DEWorkspace",
                            parameterType="Required",
                            direction="Input")
        # Allow to select Geodatabase path only
        param_Workspace.filter.list = ["Local Database"]


        """ Output Type """
        param_OutputType = arcpy.Parameter(displayName="Output Type",
                            name="output_type",
                            datatype="GPString",
                            parameterType="Required",
                            direction="Input")
        # Set a value list of output types
        param_OutputType.filter.type = "ValueList"
        param_OutputType.filter.list = ["Raster", "Vector"]
        # Default value (0=Raster)
        param_OutputType.value = param_OutputType.filter.list[0]


        """ Output Feature Class Name """
        param_OutputName = arcpy.Parameter(displayName="Output Name",
                            name="output_name",
                            datatype="GPString",
                            parameterType="Required",
                            direction="Input")
        # Default output filename
        param_OutputName.value = "PopulationGrid_Daytime"

        """ Active parameters array """
        params = [param_EcoInactivePopulation_Enable, param_EcoInactivePopulationFeatureLayer, param_EcoInactivePopulationCountField,
                  param_Workers_Enable, param_WorkersLayer, param_WorkersField,
                  param_ChildrenStudents_Enable, param_ChildrenStudentsLayer, param_ChildrenStudentsField,
                  param_Retirees_Enable, param_RetireesLayer, param_RetireesField,
                  param_TargetAreaPolygon, param_CustomGrid_Enable, param_CustomGridLayer,
                  param_GridCellSize, param_GridShapeType, param_SpatialReference,
                  param_Workspace, param_OutputType, param_OutputName]
        return params

    def isLicensed(self):
        """Set whether the tool is licensed to execute."""
        return True

    def updateParameters(self, parameters):
        """Enabling the input layers"""
        for enable_index, layer_name, out_field in self.layers:
            # If the calling field is checked, activate the layer field and the count field right after it
            parameters[enable_index + 1].enabled = bool(parameters[enable_index].value)
            parameters[enable_index + 2].enabled = bool(parameters[enable_index].value)

            # Remove count field value if Input Layer changed
            reset_field_onLayerChange(parameters[enable_index + 1], parameters[enable_index + 2])

        # If the custom grid option checked, activate the custom grid layer and deactivate parameter fields for generating a new grid
        CustomGridEnable = bool(parameters[13].value)
        parameters[14].enabled = CustomGridEnable
        parameters[15].enabled = not CustomGridEnable
        parameters[16].enabled = not CustomGridEnable
        return

    def updateMessages(self, parameters):
        """Additional field check (invoked after changing the value in the corresponding field)"""
        check_grid_size(parameters[15])

        for enable_index, layer_name, out_field in self.layers:
            if not parameters[enable_index].value:
                continue
            # Enabled layer must have a layer and a count field
            # (not right after checking the box - only once the user moves on / clicks Run)
            if parameters[enable_index].hasBeenValidated:
                if not parameters[enable_index + 1].valueAsText:
                    parameters[enable_index + 1].setErrorMessage(layer_name + " Layer must be set if enabled.")
                elif not parameters[enable_index + 2].valueAsText:
                    parameters[enable_index + 2].setErrorMessage("Number of " + layer_name + " Field must be set if the layer is enabled.")
            # Projection mismatch and count field type checks
            check_projection(parameters[enable_index + 1], layer_name + " Layer", parameters[17])
            check_count_field(parameters[enable_index + 1], parameters[enable_index + 2], "Number of " + layer_name + " Field")

        # Target Area Polygon and Custom Grid projection mismatch with defined Spatial Reference
        check_projection(parameters[12], "Target Area Polygon", parameters[17])
        if parameters[13].value:
            check_projection(parameters[14], "Custom Grid Layer", parameters[17])
            if parameters[13].hasBeenValidated and not parameters[14].valueAsText:
                parameters[14].setErrorMessage("Custom Grid Layer must be set if the custom grid option is enabled.")

        # Check if at least one input layer (partial population state) is enabled
        if not any(parameters[enable_index].value for enable_index, layer_name, out_field in self.layers):
            for enable_index, layer_name, out_field in self.layers:
                parameters[enable_index].setErrorMessage("At least one input layer must be enabled")
        return

    def execute(self, parameters, messages):
        """Performing a set of actions in GIS after clicking the RUN button"""
        arcpy.env.overwriteOutput = True

        # Load variables
        TargetAreaPolygon = parameters[12].valueAsText
        CustomGridEnable = bool(parameters[13].value)
        CustomGridLayer = parameters[14].valueAsText
        Grid_Size = parameters[15].valueAsText
        Grid_ShapeType = parameters[16].valueAsText
        Grid_SpatialReference = parameters[17].value # Reference for all layers used!
        Workspace = parameters[18].valueAsText
        OutputType = parameters[19].valueAsText
        OutputName = parameters[20].valueAsText
        EnabledLayers = [(layer_name, out_field, parameters[enable_index + 1].valueAsText, parameters[enable_index + 2].valueAsText)
                         for enable_index, layer_name, out_field in self.layers if parameters[enable_index].value]

        # Control of inputs (also when running from Python / ModelBuilder)
        if not EnabledLayers:
            arcpy.AddError("At least one input layer must be enabled.")
            raise arcpy.ExecuteError()
        for layer_name, out_field, InputLayer, CountField in EnabledLayers:
            if not InputLayer or not CountField:
                arcpy.AddError(layer_name + ": the layer and the count field must be set if the layer is enabled.")
                raise arcpy.ExecuteError()
        arcpy.AddMessage("The configuration loading was successful.")

        # Set a workspace (support layers go to the scratch Geodatabase, not to the output one)
        arcpy.env.workspace = Workspace
        arcpy.env.outputCoordinateSystem = Grid_SpatialReference
        TempWorkspace = arcpy.env.scratchGDB
        arcpy.AddMessage("The workspace \"" + Workspace + "\" has been set up.")

        # Grid
        grid_adjusted = prepare_grid(TargetAreaPolygon, CustomGridEnable, CustomGridLayer, Grid_Size, Grid_ShapeType, Grid_SpatialReference, TempWorkspace)

        # Partial Aggregations (each layer separately, joined to the grid by GridID)
        partial_values = []
        for i, (layer_name, out_field, InputLayer, CountField) in enumerate(EnabledLayers, start=1):
            values, total_input, total_grid = aggregate_to_grid(grid_adjusted, InputLayer, CountField, TargetAreaPolygon, out_field, TempWorkspace)
            partial_values.append(values)
            arcpy.AddMessage("Partial Aggregation #" + str(i) + " (" + layer_name + ") completed (in Target Area: " + str(round(total_input, 1)) + ", aggregated to grid: " + str(round(total_grid, 1)) + ").")
            if abs(total_input - total_grid) > 0.5:
                arcpy.AddWarning(layer_name + ": the aggregated total differs from the input total - some points lie outside the grid or on the boundary of two cells.")

        # Final Aggregation (partial fields + their sum in the Population field)
        out_fields = [out_field for layer_name, out_field, InputLayer, CountField in EnabledLayers]
        arcpy.management.AddFields(grid_adjusted, [[f, "DOUBLE"] for f in out_fields + ["Population"]])
        with arcpy.da.UpdateCursor(grid_adjusted, ["GridID"] + out_fields + ["Population"]) as cursor:
            for row in cursor:
                partial = [values.get(row[0], 0) for values in partial_values]
                cursor.updateRow([row[0]] + partial + [sum(partial)])
        arcpy.AddMessage("Final Aggregation completed.")

        # Output (vector / raster) and display
        CellSize = raster_cell_size(CustomGridEnable, grid_adjusted, Grid_Size)
        output_path = write_output(grid_adjusted, OutputType, Workspace, OutputName, CellSize)
        add_to_map(output_path)
        return

    def postExecute(self, parameters):
        """This method takes place after outputs are processed and
        added to the display."""
        return
